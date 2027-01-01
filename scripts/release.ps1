param(
    [string]$Python = "python",
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot/..").Path

function Invoke-ReleaseStep {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE) { throw "Release check failed: $Program $Arguments" }
}

function Get-CleanReleaseCommit {
    if (Invoke-ReleaseStep git @("status", "--porcelain", "--untracked-files=all")) {
        throw "Commit or isolate pending changes before release. Use -CheckOnly for a dry run."
    }
    Invoke-ReleaseStep git @("rev-parse", "--verify", "HEAD")
}

Push-Location $root
try {
    if (!$CheckOnly) { $commit = Get-CleanReleaseCommit }
    $source = Invoke-ReleaseStep $Python @("-m", "spec_hub.cli", "version", "--json") |
        ConvertFrom-Json
    $version = $source.repo_version
    if ($version -notmatch '^\d+\.\d+\.\d+$' -or $source.tool_version -ne $version) {
        throw "Source version mismatch."
    }
    $tag = "v$version"
    if (!$CheckOnly -and (Invoke-ReleaseStep git @("tag", "--list", $tag))) {
        throw "Tag $tag already exists."
    }
    Invoke-ReleaseStep $Python @("-m", "pytest", "-q", "-rs")

    Invoke-ReleaseStep $Python @("-m", "pytest", "verify/e2e/test_archive_e2e.py::TestArchiveRelease", "-q", "-rs")

    $output = Join-Path $root "dist/v$version"
    Invoke-ReleaseStep $Python @("-m", "build", "--outdir", $output)
    $wheel = Join-Path $output "spec_hub-$version-py3-none-any.whl"
    $sdist = Join-Path $output "spec_hub-$version.tar.gz"
    Get-Item -LiteralPath $wheel, $sdist | Out-Null

    # Keep wheel validation isolated from the editable development install.
    $check = Join-Path $root ".venv/release-check"
    Invoke-ReleaseStep $Python @("-m", "venv", $check)
    $pythonCheck = Join-Path $check "Scripts/python.exe"
    $cli = Join-Path $check "Scripts/spechub.exe"
    Invoke-ReleaseStep $pythonCheck @("-m", "pip", "install", "--force-reinstall", $wheel)
    Invoke-ReleaseStep $pythonCheck @("-m", "pip", "check")
    Push-Location $check
    try {
        $short = Invoke-ReleaseStep $cli @("--version")
        if ($short -ne "spechub $version") { throw "Unexpected CLI version: $short" }
    } finally {
        Pop-Location
    }
    $installed = Invoke-ReleaseStep $cli @("version", "--json") | ConvertFrom-Json
    if ($installed.repo_version -ne $version -or $installed.tool_version -ne $version -or
        $installed.release_date -ne $source.release_date) {
        throw "Wheel version or date mismatch."
    }
    Get-FileHash -LiteralPath $wheel, $sdist -Algorithm SHA256 |
        ForEach-Object { "$($_.Hash)  $([IO.Path]::GetFileName($_.Path))" } |
        Set-Content -LiteralPath "$output/SHA256SUMS" -Encoding ASCII
    Write-Host "Verified $tag in $output."
    if (!$CheckOnly) {
        if ((Get-CleanReleaseCommit) -ne $commit) { throw "HEAD changed during release." }
        Invoke-ReleaseStep git @("tag", "-a", $tag, "-m", "Spec Hub $tag", $commit)
        Write-Host "Created local annotated tag $tag at $commit. Nothing pushed."
    }
} finally {
    Pop-Location
}
