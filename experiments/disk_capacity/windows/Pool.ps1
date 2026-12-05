Set-StrictMode -Version 2

function Write-JsonFile([string]$Path, $Value) {
    $text = ConvertTo-Json -InputObject $Value -Depth 30
    $temporary = $Path + '.tmp'
    [IO.File]::WriteAllText($temporary, $text, (New-Object Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $temporary -Destination $Path -Force -ErrorAction Stop
}
function Read-JsonFile([string]$Path) { Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json }
function Get-SystemFreeBytes { return ([IO.DriveInfo]::new($env:SystemDrive+'\')).AvailableFreeSpace }

function Invoke-OwnedProcess([string]$Executable, [string]$Arguments, [string]$Base, [string]$Name, [int]$TimeoutMs = 180000) {
    if ($Name -notmatch '^[a-z0-9_]+$') { throw 'Invalid process log name' }
    $process = New-Object Diagnostics.Process
    $process.StartInfo.FileName = $Executable
    $process.StartInfo.Arguments = $Arguments
    $process.StartInfo.UseShellExecute = $false
    $process.StartInfo.CreateNoWindow = $true
    $process.StartInfo.RedirectStandardOutput = $true
    $process.StartInfo.RedirectStandardError = $true
    $stdout = $null; $stderr = $null; $outTask = $null; $errTask = $null
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $receipt = @{ executable=$Executable; arguments=$Arguments; exit_code=$null; timed_out=$false
        powershell_version=$PSVersionTable.PSVersion.ToString(); started_at_utc=[DateTime]::UtcNow.ToString('o') }
    try {
        $stdout = [IO.File]::Open((Join-Path $Base ($Name+'.stdout.txt')),[IO.FileMode]::Create,[IO.FileAccess]::Write,[IO.FileShare]::Read)
        $stderr = [IO.File]::Open((Join-Path $Base ($Name+'.stderr.txt')),[IO.FileMode]::Create,[IO.FileAccess]::Write,[IO.FileShare]::Read)
        if (-not $process.Start()) { throw ('Could not start '+$Name) }
        $receipt.process_id = $process.Id
        $outTask = $process.StandardOutput.BaseStream.CopyToAsync($stdout)
        $errTask = $process.StandardError.BaseStream.CopyToAsync($stderr)
        if (-not $process.WaitForExit($TimeoutMs)) {
            $receipt.timed_out = $true
            $process.Kill()
            if (-not $process.WaitForExit(10000)) { throw ('The timed-out process did not stop: '+$Name) }
        }
        if (-not $outTask.Wait(10000) -or -not $errTask.Wait(10000)) { throw ('Process output did not finish: '+$Name) }
        $exitCode = $process.ExitCode
        if ($null -eq $exitCode) { throw ('The process exit code is unavailable: '+$Name) }
        $receipt.exit_code = [int]$exitCode
        if ($receipt.timed_out) { throw ('Process timed out: '+$Name) }
        if ($exitCode -ne 0) { throw ('Process failed: '+$Name+'; exit='+$exitCode+'. Native output is in '+$Name+'.stdout.txt / .stderr.txt') }
    } catch {
        $receipt.error = $_.Exception.ToString()
        throw
    } finally {
        if ($receipt.ContainsKey('process_id')) {
            try {
                if (-not $process.HasExited) { $process.Kill(); $null=$process.WaitForExit(10000) }
                if ($outTask) { $null=$outTask.Wait(10000) }
                if ($errTask) { $null=$errTask.Wait(10000) }
            } catch { $receipt.output_cleanup_error=$_.Exception.ToString() }
        }
        if ($stdout) { $stdout.Dispose() }
        if ($stderr) { $stderr.Dispose() }
        $receipt.elapsed_ms = $timer.ElapsedMilliseconds
        Write-JsonFile (Join-Path $Base ($Name+'.process.json')) $receipt
        $process.Dispose()
    }
    return $receipt
}

function Invoke-DiskPart([string[]]$Commands, [string]$Base, [string]$Name) {
    $script = Join-Path $Base ($Name + '.diskpart.txt')
    foreach ($line in $Commands) { if ($line -match '[\r\n]' -or $line -match '[^\x20-\x7e]') { throw 'Unexpected DiskPart command encoding' } }
    [IO.File]::WriteAllLines($script, ($Commands + @('exit')), [Text.Encoding]::ASCII)
    Invoke-OwnedProcess (Join-Path $env:SystemRoot 'System32\diskpart.exe') ('/s "' + $script + '"') $Base $Name | Out-Null
}

function Assert-PoolOwner($Pool) {
    if ([string]$Pool.id -notmatch '^[0-9]{8}_[0-9]{6}_[a-f0-9]{8}$') { throw 'Invalid pool identity' }
    $expectedBase = Join-Path $env:LOCALAPPDATA ('Coursework\DiskCapacity\runs\'+$Pool.id)
    if ([IO.Path]::GetFullPath([string]$Pool.base) -ine [IO.Path]::GetFullPath($expectedBase)) { throw 'Unexpected pool directory' }
    if ([IO.Path]::GetFullPath([string]$Pool.image) -ine [IO.Path]::GetFullPath((Join-Path $expectedBase 'pool.vhd'))) { throw 'Unexpected VHD path' }
    if ([string]$Pool.root -notmatch '^[R-Z]:\\$' -or [string]$Pool.root -ieq ($env:SystemDrive+'\')) { throw 'Invalid data drive' }
    $owner = Read-JsonFile (Join-Path $expectedBase 'pool-owner.json')
    if ($owner.id -ne $Pool.id -or $owner.image -ne $Pool.image) { throw 'Pool owner differs' }
    foreach ($directory in @($expectedBase,(Split-Path $expectedBase -Parent),(Split-Path (Split-Path $expectedBase -Parent) -Parent))) {
        if (((Get-Item -LiteralPath $directory -ErrorAction Stop).Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Unexpected junction in the pool owner path' }
    }
}

function Assert-PoolPath($Pool) {
    Assert-PoolOwner $Pool
    $item = Get-Item -LiteralPath $Pool.image -ErrorAction Stop
    $forbidden = [IO.FileAttributes]::ReparsePoint -bor [IO.FileAttributes]::SparseFile -bor [IO.FileAttributes]::Compressed
    if (($item.Attributes -band $forbidden) -ne 0 -or $item.Length -lt 1278MB -or $item.Length -gt (1280MB+1MB)) { throw 'The VHD is not the fixed bounded file created by this experiment' }
}

function Wait-PoolDisk($Pool, [int]$TimeoutSeconds = 20) {
    $watch=[Diagnostics.Stopwatch]::StartNew(); $lastError=''
    do {
        try {
            $image=Get-DiskImage -ImagePath $Pool.image -ErrorAction Stop
            if ($image.Attached) {
                $disk=$image | Get-Disk -ErrorAction Stop
                if ($disk) { return $disk }
            }
        } catch { $lastError=$_.Exception.Message }
        Start-Sleep -Milliseconds 250
    } while ($watch.Elapsed.TotalSeconds -lt $TimeoutSeconds)
    throw ('The owned VHD did not become visible to Storage: '+$lastError)
}

function Wait-PoolMounted($Pool, [int]$TimeoutSeconds = 20) {
    $watch=[Diagnostics.Stopwatch]::StartNew();$lastError=''
    do {
        try {
            $letter=$Pool.root.Substring(0,1)
            $volume=Get-Volume -DriveLetter $letter -ErrorAction Stop
            $space=New-Object IO.DriveInfo($Pool.root)
            if ($volume.FileSystem -eq 'NTFS' -and $volume.FileSystemLabel -eq $Pool.label -and $space.IsReady) { return }
        } catch { $lastError=$_.Exception.Message }
        Start-Sleep -Milliseconds 250
    } while ($watch.Elapsed.TotalSeconds -lt $TimeoutSeconds)
    throw ('The owned NTFS volume did not become ready: '+$lastError)
}

function Get-PoolInfo($Pool) {
    Assert-PoolPath $Pool
    $disk = Wait-PoolDisk $Pool
    if ($disk.IsBoot -or $disk.IsSystem -or $disk.Size -lt 1278MB -or $disk.Size -gt 1280MB) { throw 'The selected disk is not the bounded non-system VHD' }
    $letter = $Pool.root.Substring(0,1)
    $part = Get-Partition -DriveLetter $letter -ErrorAction Stop
    if ($part.DiskNumber -ne $disk.Number) { throw 'The drive letter points to another disk' }
    $vol = Get-Volume -DriveLetter $letter -ErrorAction Stop
    if ($vol.FileSystem -ne 'NTFS' -or $vol.FileSystemLabel -ne $Pool.label) { throw 'The NTFS pool label differs' }
    $owner = Read-JsonFile (Join-Path $Pool.root '.cw-owner.json')
    if ($owner.id -ne $Pool.id) { throw 'The NTFS volume owner differs' }
    $space = New-Object IO.DriveInfo($Pool.root)
    return @{ filesystem=[string]$vol.FileSystem; label=[string]$vol.FileSystemLabel; serial=[string]$vol.UniqueId
        total_bytes=[long]$space.TotalSize; free_bytes=[long]$space.AvailableFreeSpace; is_boot=[bool]$disk.IsBoot
        is_system=[bool]$disk.IsSystem; system_drive=($letter+':' -ieq $env:SystemDrive); disk_number=[int]$disk.Number; disk_capacity_bytes=[long]$disk.Size }
}

function New-DiskPool([string]$Identity) {
    if ($Identity -notmatch '^[0-9]{8}_[0-9]{6}_[a-f0-9]{8}$') { throw 'Invalid experiment ID' }
    if ((Get-SystemFreeBytes) -lt 8GB) { throw 'Keep at least 8 GiB free on the Windows system disk' }
    $runs = Join-Path $env:LOCALAPPDATA 'Coursework\DiskCapacity\runs'
    foreach ($manifest in @(Get-ChildItem -LiteralPath $runs -Filter 'pool-owner.json' -Recurse -ErrorAction SilentlyContinue)) {
        $prior = Read-JsonFile $manifest.FullName
        if (Test-Path -LiteralPath $prior.image) { throw 'An earlier test VHD remains. Run Cleanup-Disk.cmd before starting another series.' }
    }
    $base = Join-Path $env:LOCALAPPDATA ('Coursework\DiskCapacity\runs\'+$Identity)
    if (Test-Path -LiteralPath $base) { throw 'This run directory already exists; use Cleanup-Disk.cmd' }
    if ($base -match '[^\x20-\x7e]|["\r\n]') { throw 'This package expects an ASCII Windows user path (the existing Dmitrij account)' }
    New-Item -ItemType Directory -Path $base -ErrorAction Stop | Out-Null
    $drive = @('Z','Y','X','W','V','U','T','S','R') | Where-Object { -not (Test-Path -LiteralPath ($_+':\')) -and -not (Get-PSDrive -Name $_ -ErrorAction SilentlyContinue) } | Select-Object -First 1
    if (-not $drive) { throw 'No unused data-drive letter R-Z' }
    $pool = @{ id=$Identity; base=$base; image=(Join-Path $base 'pool.vhd'); root=($drive+':\'); label=('cwD'+$Identity.Substring($Identity.Length-8)) }
    Write-JsonFile (Join-Path $base 'pool-owner.json') $pool
    Invoke-DiskPart @(('create vdisk file="'+$pool.image+'" maximum=1280 type=fixed'),('select vdisk file="'+$pool.image+'"'),'attach vdisk') $base 'create'
    Assert-PoolPath $pool
    $disk = Wait-PoolDisk $pool
    if ($disk.IsBoot -or $disk.IsSystem -or $disk.Size -lt 1278MB -or $disk.Size -gt 1280MB -or $disk.PartitionStyle -ne 'RAW') { throw 'Refusing to format anything except this new blank VHD' }
    Invoke-DiskPart @(('select vdisk file="'+$pool.image+'"'),'create partition primary',('format fs=ntfs quick label="'+$pool.label+'"'),('assign letter='+$drive)) $base 'format'
    Wait-PoolMounted $pool
    Write-JsonFile (Join-Path $pool.root '.cw-owner.json') @{id=$Identity}
    $info = Get-PoolInfo $pool
    $test=Join-Path $pool.root '.cw-storage-check.bin'
    [IO.File]::Open($test,[IO.FileMode]::CreateNew).Dispose()
    try {
        $check=[DiskWorkload]::Write($test,1MB,$false)
        if ($check[0] -ne 1MB -or $check[1] -ne 0 -or [DiskWorkload]::Allocated($test) -lt 1MB) { throw 'The NTFS physical-write self-check failed' }
    } finally { Remove-Item -LiteralPath $test -Force -ErrorAction Stop }
    $info = Get-PoolInfo $pool
    $pool.initial_free_bytes = $info.free_bytes
    Write-JsonFile (Join-Path $base 'pool-owner.json') $pool
    return $pool
}

function New-PoolPhase($Pool, [string]$PhaseId) {
    $null = Get-PoolInfo $Pool
    if ($PhaseId -notmatch '^[a-z0-9_]{8,100}$') { throw 'Invalid phase ID' }
    $path = Join-Path $Pool.root $PhaseId
    if (Test-Path -LiteralPath $path) { throw 'Phase directory already exists' }
    New-Item -ItemType Directory -Path $path | Out-Null
    Write-JsonFile (Join-Path $path '.phase-owner.json') @{id=$Pool.id; phase_id=$PhaseId}
    $project = Join-Path $path 'project'
    New-Item -ItemType Directory -Path $project | Out-Null
    foreach ($name in @('warmup1','warmup2') + @(1..12 | ForEach-Object {'probe'+$_})) {
        [IO.File]::WriteAllBytes((Join-Path $project ($name+'.txt')), [byte[]]@())
    }
    return $path
}

function Remove-PoolPhase($Pool, [string]$PhaseId) {
    $null = Get-PoolInfo $Pool
    if ($PhaseId -notmatch '^[a-z0-9_]{8,100}$') { throw 'Invalid phase ID' }
    $path = Join-Path $Pool.root $PhaseId
    $owner = Read-JsonFile (Join-Path $path '.phase-owner.json')
    if ($owner.id -ne $Pool.id -or $owner.phase_id -ne $PhaseId) { throw 'Phase owner differs' }
    if (@(Get-ChildItem -LiteralPath $path -Recurse -Force | Where-Object { ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 }).Count -ne 0) { throw 'Unexpected junction in the test volume' }
    Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop
    $info = Get-PoolInfo $Pool
    if ([math]::Abs($info.free_bytes - $Pool.initial_free_bytes) -gt 8MB) { throw 'Free space did not return after phase cleanup' }
    return $info
}

function Close-DiskPool($Pool) {
    Assert-PoolOwner $Pool
    if (-not (Test-Path -LiteralPath $Pool.image -PathType Leaf)) { return @{verified=$true; vhd_removed=$true; already_absent=$true} }
    Assert-PoolPath $Pool
    $image = Get-DiskImage -ImagePath $Pool.image -ErrorAction Stop
    if ($image.Attached) {
        $disk = $image | Get-Disk -ErrorAction Stop
        if ($disk.IsBoot -or $disk.IsSystem -or $disk.Size -lt 1278MB -or $disk.Size -gt 1280MB) { throw 'Refusing to detach a different disk' }
        Invoke-DiskPart @(('select vdisk file="'+$Pool.image+'"'),'detach vdisk') $Pool.base 'detach'
    }
    $watch=[Diagnostics.Stopwatch]::StartNew()
    while ((Get-DiskImage -ImagePath $Pool.image -ErrorAction Stop).Attached) {
        if ($watch.Elapsed.TotalSeconds -gt 20) { throw 'VHD is still attached; it has been retained' }
        Start-Sleep -Milliseconds 250
    }
    Remove-Item -LiteralPath $Pool.image -Force -ErrorAction Stop
    return @{verified=$true; vhd_removed=(-not (Test-Path -LiteralPath $Pool.image))}
}

Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
public static class DiskWorkload {
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, ExactSpelling=true, SetLastError=true)]
    private static extern uint GetCompressedFileSizeW(string name, out uint high);
    public static long Allocated(string name) {
        uint high; uint low=GetCompressedFileSizeW(name,out high);
        if(low==UInt32.MaxValue && Marshal.GetLastWin32Error()!=0) throw new Win32Exception(Marshal.GetLastWin32Error());
        return (long)(((ulong)high<<32)|low);
    }
    public static int FillOwned(Stream stream, long requested, bool tail, byte[] buffer) {
        int error=0;
        try {
            if(stream.Length!=0) throw new IOException("Workload file was not empty at preparation");
            while(stream.Position<requested) {
                try {stream.Write(buffer,0,(int)Math.Min(buffer.Length,requested-stream.Position));}
                catch(IOException ex) {error=ex.HResult & 65535; if(error!=39 && error!=112) throw; break;}
            }
            if(error!=0 && tail) {
                for(int i=0;i<2048 && stream.Position<requested;i++) {
                    try {stream.Write(buffer,0,(int)Math.Min(4096,requested-stream.Position));}
                    catch(IOException ex) {error=ex.HResult & 65535;if(error!=39 && error!=112) throw;break;}
                }
            }
            try {
                var native=stream as FileStream;
                if(native!=null) native.Flush(true); else stream.Flush();
            } catch(IOException ex) {error=ex.HResult & 65535;if(error!=39 && error!=112) throw;}
        } finally {
            try {stream.Dispose();} catch(IOException ex) {error=ex.HResult & 65535;if(error!=39 && error!=112) throw;}
        }
        return error;
    }
    public static long[] Write(string name, long requested, bool tail) {
        byte[] buffer=new byte[8*1024*1024];
        using(var rng=RandomNumberGenerator.Create()) rng.GetBytes(buffer);
        var stream=new FileStream(name,FileMode.Open,FileAccess.Write,FileShare.None,1,FileOptions.WriteThrough);
        int error=FillOwned(stream,requested,tail,buffer);
        return new long[]{new FileInfo(name).Length,error};
    }
}
'@

function Set-DiskLoad($Pool, [string]$PhaseId, $Operations) {
    $before = Get-PoolInfo $Pool
    $phase = Join-Path $Pool.root $PhaseId
    $owner = Read-JsonFile (Join-Path $phase '.phase-owner.json')
    if ($owner.id -ne $Pool.id -or $owner.phase_id -ne $PhaseId -or @($Operations).Count -gt 2) { throw 'Unexpected workload ownership' }
    $images = @()
    foreach ($operation in @($Operations)) {
        if ([string]$operation -notmatch '^[a-f0-9-]{36}$') { throw 'Invalid admitted operation' }
        [IO.File]::Open((Join-Path $phase ($operation+'.raw')),[IO.FileMode]::CreateNew).Dispose()
    }
    $oracle = Join-Path $phase 'write-oracle.bin'
    [IO.File]::Open($oracle,[IO.FileMode]::CreateNew).Dispose()
    foreach ($operation in @($Operations)) {
        if ([string]$operation -notmatch '^[a-f0-9-]{36}$') { throw 'Invalid admitted operation' }
        $file = Join-Path $phase ($operation+'.raw')
        $result = [DiskWorkload]::Write($file,1GB,$true)
        $item = Get-Item -LiteralPath $file
        $images += @{ operation_id=[string]$operation; requested_bytes=[long]1GB; bytes_written=[long]$result[0]
            length_bytes=[long]$item.Length; allocated_bytes=[DiskWorkload]::Allocated($file); win32_error=[int]$result[1]
            sparse=(($item.Attributes -band [IO.FileAttributes]::SparseFile) -ne 0)
            compressed=(($item.Attributes -band [IO.FileAttributes]::Compressed) -ne 0) }
    }
    $r = [DiskWorkload]::Write($oracle,256KB,$false)
    $proof = @{success=($r[0] -eq 256KB -and $r[1] -eq 0); win32_error=[int]$r[1]; bytes_written=[long]$r[0]}
    Remove-Item -LiteralPath $oracle -Force
    return @{images=@($images); oracle=$proof; before=$before; volume=(Get-PoolInfo $Pool)}
}
