param(
    [string]$Python = "python",
    [switch]$Dev
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot/..").Path
$scriptsDir = & $Python -c "import sysconfig; print(sysconfig.get_path('scripts'))"
if ($LASTEXITCODE) { throw "Cannot locate Python scripts directory." }
foreach ($name in @("spechub.exe", "spechub-desktop.exe")) {
    $launcher = Join-Path $scriptsDir $name
    if (Test-Path -LiteralPath $launcher) {
        try {
            $handle = [IO.File]::Open($launcher, "Open", "ReadWrite", "None")
            $handle.Dispose()
        } catch [IO.IOException] {
            throw "$launcher is in use. Close this Spec Hub instance before reinstalling."
        }
    }
}
$target = if ($Dev) { "${root}[dev]" } else { $root }
& $Python -m pip install --editable $target
if ($LASTEXITCODE) { throw "Editable installation failed." }

# Ignore the working directory so it cannot hide a stale installation.
& $Python -P -c @'
import importlib.metadata as metadata
import sys
from pathlib import Path
import spec_hub

source = Path(spec_hub.__file__).resolve()
if source != Path(sys.argv[1]) / 'spec_hub' / '__init__.py':
    raise SystemExit(f'Unexpected package location: {source}')
if metadata.version('spec-hub') != spec_hub.__version__:
    raise SystemExit('Installed metadata does not match the source version.')
print(f'spechub {spec_hub.__version__} -> {source}')
'@ $root
if ($LASTEXITCODE) { throw "Editable installation verification failed." }
