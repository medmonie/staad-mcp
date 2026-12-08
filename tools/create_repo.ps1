# Creates the public GitHub repository medmonie/staad-mcp if it does not exist yet (run by publish_to_github.bat).
# Empty repository (no README, licence or .gitignore from GitHub): the first push brings everything.
# Uses the GitHub sign-in that Git Credential Manager stores, the same one git push and publish_release.ps1 use.
param(
    [string]$Repo = 'medmonie/staad-mcp',
    [string]$Description = 'STAAD.Pro MCP server: connects Claude Desktop, Codex, Gemini CLI and Antigravity to Bentley STAAD.Pro through OpenSTAAD (one tool, one exe).'
)
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$owner, $name = $Repo -split '/', 2

# A public repository answers without a sign-in.
try {
    Invoke-RestMethod -Method Get -Uri "https://api.github.com/repos/$Repo" -Headers @{ 'User-Agent' = 'staad-mcp-publish' } | Out-Null
    Write-Output "REPO_EXISTS $Repo"
    exit 0
} catch {
    $code = 0
    if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
    if ($code -ne 404) { throw "Could not check https://github.com/$Repo (HTTP $code): $($_.Exception.Message)" }
}

# Asks Git Credential Manager for the stored sign-in; it opens its sign-in window if there is none yet.
$cred = "protocol=https`nhost=github.com`n`n" | git credential fill
$token = ($cred | Where-Object { $_ -like 'password=*' }) -replace '^password=', ''
$user = ($cred | Where-Object { $_ -like 'username=*' }) -replace '^username=', ''
if (-not $token) { throw 'No GitHub sign-in available: sign in when the Git Credential Manager window asks, then run this again.' }
$headers = @{ Authorization = "Bearer $token"; Accept = 'application/vnd.github+json'; 'X-GitHub-Api-Version' = '2022-11-28'; 'User-Agent' = 'staad-mcp-publish' }

$me = Invoke-RestMethod -Method Get -Uri 'https://api.github.com/user' -Headers $headers
$payload = @{ name = $name; description = $Description; private = $false; has_issues = $true; has_wiki = $false; auto_init = $false }
if ($me.login -ieq $owner) { $uri = 'https://api.github.com/user/repos' } else { $uri = "https://api.github.com/orgs/$owner/repos" }
$json = $payload | ConvertTo-Json
$created = Invoke-RestMethod -Method Post -Uri $uri -Headers $headers -Body ([Text.Encoding]::UTF8.GetBytes($json)) -ContentType 'application/json'
# Tells Git Credential Manager the sign-in worked, so it keeps it.
"protocol=https`nhost=github.com`nusername=$user`npassword=$token`n`n" | git credential approve
Write-Output "REPO_CREATED $($created.html_url) (public)"
