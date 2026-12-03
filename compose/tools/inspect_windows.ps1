$ErrorActionPreference = 'Stop'
$cpu = Get-CimInstance Win32_Processor | Select-Object Name, NumberOfCores, NumberOfLogicalProcessors, VirtualizationFirmwareEnabled, SecondLevelAddressTranslationExtensions
$system = Get-CimInstance Win32_ComputerSystem
$os = Get-CimInstance Win32_OperatingSystem
$disks = Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | Select-Object DeviceID, Size, FreeSpace
$hyperVCommand = [bool](Get-Command Get-VM -ErrorAction SilentlyContinue)
[ordered]@{
    OS = $os.Caption
    Version = $os.Version
    RAM_GiB = [Math]::Round($system.TotalPhysicalMemory / 1GB, 2)
    HypervisorPresent = $system.HypervisorPresent
    HyperVModuleAvailable = $hyperVCommand
    CPU = @($cpu)
    Disks = @($disks)
} | ConvertTo-Json -Depth 5
