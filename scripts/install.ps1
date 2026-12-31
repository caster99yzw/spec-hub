param(
    [string]$Python = "python",
    [switch]$Dev
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot/..").Path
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
