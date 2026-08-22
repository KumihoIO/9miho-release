[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,
    [Parameter(Mandatory = $true)]
    [string]$Zone,
    [string]$NamePrefix = "miho-comfy",
    [switch]$PlanOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$InstanceName = "$NamePrefix-worker"

Write-Host "Stop plan: $ProjectId / $Zone / $InstanceName"
if ($PlanOnly) {
    Write-Host "PlanOnly: no VM state was changed."
    return
}

$instance = & gcloud compute instances describe $InstanceName `
    --project $ProjectId --zone $Zone --format json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0) { throw "Could not inspect VM $InstanceName." }
if ($instance.labels.app -ne "9miho-cloud" -or
    $instance.labels.'managed-by' -ne "9miho-public-kit") {
    throw "Refusing to stop a VM that is not owned by the 9miho public kit."
}
& gcloud compute instances stop $InstanceName --project $ProjectId --zone $Zone
if ($LASTEXITCODE -ne 0) { throw "Could not stop VM $InstanceName." }
