# Builds one plugin at a commit against a ChaosGate release and checks the result. -Out gets the files that go into the zip.
param(
    [Parameter(Mandatory)][string]$Name,
    [Parameter(Mandatory)][string]$Version,
    [Parameter(Mandatory)][string]$Repository,
    [Parameter(Mandatory)][string]$Commit,
    [Parameter(Mandatory)][string]$Project,
    [Parameter(Mandatory)][string]$Tag,
    [Parameter(Mandatory)][string]$Work,
    [Parameter(Mandatory)][string]$Out
)
$ErrorActionPreference = 'Stop'
$env:GIT_TERMINAL_PROMPT = '0'
$source = Join-Path $Work 'source'
$app = Join-Path $Work 'chaosgate'
git clone -q -c core.autocrlf=false --no-checkout $Repository $source
if ($LASTEXITCODE) { throw 'the source could not be cloned' }
git -C $source -c advice.detachedHead=false checkout -q $Commit
if ($LASTEXITCODE) { throw 'the commit could not be checked out' }
git clone -q -c core.autocrlf=false --depth 1 -c advice.detachedHead=false --branch $Tag https://github.com/dotChaosGate/ChaosGate $app
if ($LASTEXITCODE) { throw 'ChaosGate could not be cloned' }

# Only the plugin's own folder is built, so a diff of that folder shows everything that can change the result.
$folder = Join-Path $app "plugins\$Name"
New-Item -ItemType Directory -Force (Split-Path $folder) | Out-Null
Copy-Item (Join-Path $source (Split-Path $Project)) $folder -Recurse
Remove-Item $source -Recurse -Force

$env:CHAOSGATE_PUBLIC = '1'
$env:ChaosGateRepo = $app
dotnet publish (Join-Path $folder (Split-Path $Project -Leaf)) -c Release -o $Out -p:IncludeSourceRevisionInInformationalVersion=false -nologo -v q
if ($LASTEXITCODE) { throw 'the plugin does not build' }
Get-ChildItem $Out -Recurse -Include *.pdb | Remove-Item -Force

$json = Get-Content (Join-Path $Out 'plugin.json') -Raw | ConvertFrom-Json
if ($json.InternalName -cne $Name -or $json.Version -cne $Version) { throw "built $($json.InternalName) $($json.Version), not $Name $Version" }
if (-not $json.Assembly -or -not (Test-Path (Join-Path $Out $json.Assembly))) { throw "$($json.Assembly) is missing from the build" }
if (Get-ChildItem $Out -Recurse -Filter 'ChaosGate.Framework*') { throw 'the build carries a copy of the framework; set Private="false" on the reference' }
Get-ChildItem $Out -Recurse -File | ForEach-Object { '{0}  {1}' -f (Get-FileHash $_.FullName).Hash.ToLower(), $_.FullName.Substring((Resolve-Path $Out).Path.Length + 1) }
