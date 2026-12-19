param(
    [Parameter(Mandatory)][string]$Path,
    [Parameter(Mandatory)][string]$Root
)
$ErrorActionPreference = 'Stop'
$trusted = @(
    'S-1-5-18',       # SYSTEM
    'S-1-5-32-544',   # Administrators
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464' # TrustedInstaller
)
$sid = [System.Security.Principal.SecurityIdentifier]
$rights = [System.Security.AccessControl.FileSystemRights]
$writeMask = $rights::Write -bor $rights::Delete -bor $rights::DeleteSubdirectoriesAndFiles -bor
             $rights::ChangePermissions -bor $rights::TakeOwnership -bor 0x50000000
$item = Get-Item -Force -LiteralPath $Path
while ($item) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Reparse point in deployment: $item"
    }
    $acl = Get-Acl -LiteralPath $item.FullName
    if ($acl.GetOwner($sid).Value -notin $trusted) {
        throw "Untrusted owner: $item"
    }
    foreach ($rule in $acl.GetAccessRules($true, $true, $sid)) {
        if ($rule.AccessControlType -ne 'Allow' -or
            ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) {
            continue
        }
        if (($rule.FileSystemRights -band $writeMask) -and $rule.IdentityReference.Value -notin $trusted) {
            throw "Untrusted write permission on $item for $($rule.IdentityReference)"
        }
    }
    if ($item.FullName -eq $Root) { exit 0 }
    $item = if ($item -is [IO.DirectoryInfo]) { $item.Parent } else { $item.Directory }
}
throw "Deployment outside $Root"
