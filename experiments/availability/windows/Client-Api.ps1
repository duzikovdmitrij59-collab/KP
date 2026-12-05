function Read-PairConnection([string]$Path) {
    $value = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($value.api -ne 'http://192.168.64.1:8110' -or $value.token -notmatch '^[a-f0-9]{48}$') { throw 'Invalid experiment connection' }
    return $value
}

function Invoke-PairRequest($Connection, [string]$Path, [string]$Method = 'Get', $Json = $null, [string]$File = '', [int]$Timeout = 20) {
    if ($Path -notmatch '^/client/[a-z/_0-9]+$') { throw 'Invalid controller route' }
    for ($attempt = 0; $attempt -lt 3; $attempt++) {
        try {
            $options = @{ Uri = ([string]$Connection.api + $Path); Method = $Method
                Headers = @{ Authorization = 'Bearer ' + [string]$Connection.token }; TimeoutSec = $Timeout }
            if ($File) { $options['InFile'] = $File; $options['ContentType'] = 'application/zip' }
            elseif ($null -ne $Json) { $options['Body'] = ConvertTo-Json -InputObject $Json -Depth 20; $options['ContentType'] = 'application/json; charset=utf-8' }
            return Invoke-RestMethod @options
        } catch {
            $status = 0
            if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
            if ($attempt -eq 2 -or $status -in @(400,401,403,404,409,413,422)) { throw }
            Start-Sleep -Seconds ($attempt + 1)
        }
    }
}
