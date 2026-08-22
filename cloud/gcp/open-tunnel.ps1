[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$ProjectId,
    [Parameter(Mandatory = $true)][string]$Zone,
    [string]$NamePrefix = "miho-comfy",
    [ValidateRange(1024, 65535)][int]$LocalPort = 8188,
    [switch]$StartIfStopped
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$InstanceName = "$NamePrefix-worker"

if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
    throw "gcloud is not available. Run setup.ps1 or install Google Cloud CLI first."
}
$status = (& gcloud compute instances describe $InstanceName --project $ProjectId --zone $Zone `
    --format='value(status)').Trim()
if ($LASTEXITCODE -ne 0) { throw "Cannot read VM $InstanceName." }

if ($status -eq "TERMINATED") {
    if (-not $StartIfStopped) {
        throw "VM is stopped. Repeat with -StartIfStopped; starting it resumes compute billing."
    }
    Write-Warning "Starting $InstanceName resumes compute billing. Close the tunnel and stop the VM when finished."
    & gcloud compute instances start $InstanceName --project $ProjectId --zone $Zone
    if ($LASTEXITCODE -ne 0) { throw "Could not start $InstanceName." }
}

Write-Host "Opening http://127.0.0.1:$LocalPort through IAP. Keep this terminal open."
Write-Host "When finished, stop compute billing with:"
Write-Host "  gcloud compute instances stop $InstanceName --project $ProjectId --zone $Zone"
& gcloud compute ssh $InstanceName --project $ProjectId --zone $Zone --tunnel-through-iap -- `
    -N -L "${LocalPort}:127.0.0.1:8188"
if ($LASTEXITCODE -ne 0) { throw "IAP tunnel exited with code $LASTEXITCODE." }
