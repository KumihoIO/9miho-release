[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,
    [Parameter(Mandatory = $true)]
    [string]$Zone,
    [string]$NamePrefix = "miho-comfy",
    [switch]$DeleteModelDisk,
    [switch]$PlanOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$InstanceName = "$NamePrefix-worker"
$DiskName = "$NamePrefix-models"

Write-Host "Teardown plan: delete VM $InstanceName"
Write-Host "Model disk: $(if ($DeleteModelDisk) { "DELETE $DiskName" } else { "retain $DiskName" })"
Write-Warning "Network, NAT, IAM, Secret Manager, and API configuration are retained for explicit manual review."
if ($PlanOnly) {
    Write-Host "PlanOnly: no resource was changed."
    return
}
if ((Read-Host "Type '$InstanceName' to authorize VM deletion").Trim() -cne $InstanceName) {
    throw "Confirmation mismatch; no resource was deleted."
}

$instanceJson = & gcloud compute instances describe $InstanceName `
    --project $ProjectId --zone $Zone --format json
if ($LASTEXITCODE -eq 0) {
    $instance = $instanceJson | ConvertFrom-Json
    if ($instance.labels.app -ne "9miho-cloud" -or
        $instance.labels.'managed-by' -ne "9miho-public-kit") {
        throw "Refusing to delete a VM that is not owned by the 9miho public kit."
    }
    & gcloud compute instances delete $InstanceName --project $ProjectId --zone $Zone --quiet
    if ($LASTEXITCODE -ne 0) { throw "Could not delete VM $InstanceName." }
}

if ($DeleteModelDisk) {
    if ((Read-Host "Type '$DiskName' to authorize permanent model-disk deletion").Trim() -cne $DiskName) {
        throw "Disk confirmation mismatch; the model disk was retained."
    }
    $disk = & gcloud compute disks describe $DiskName `
        --project $ProjectId --zone $Zone --format json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { throw "Could not inspect model disk $DiskName." }
    if ($disk.labels.app -ne "9miho-cloud" -or
        $disk.labels.'managed-by' -ne "9miho-public-kit") {
        throw "Refusing to delete a disk that is not owned by the 9miho public kit."
    }
    & gcloud compute disks delete $DiskName --project $ProjectId --zone $Zone --quiet
    if ($LASTEXITCODE -ne 0) { throw "Could not delete model disk $DiskName." }
}
