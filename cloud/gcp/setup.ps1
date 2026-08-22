[CmdletBinding()]
param(
    [string]$ProjectId,
    [string]$Zone,
    [string]$NamePrefix = "miho-comfy",
    [string]$MachineType = "g4-standard-48",
    [ValidateSet("SPOT", "STANDARD")]
    [string]$ProvisioningModel = "SPOT",
    [ValidateRange(150, 2048)]
    [int]$BootDiskGb = 150,
    [ValidateRange(200, 65536)]
    [int]$ModelDiskGb = 300,
    [ValidateRange(60, 1440)]
    [int]$MaxRuntimeMinutes = 360,
    [string[]]$Bundles = @("ltx23-hdr"),
    [string]$CloudKitRevision,
    [switch]$InstallMissingCli,
    [switch]$PlanOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$CloudRoot = Split-Path -Parent $ScriptRoot
$ManifestPath = Join-Path $CloudRoot "models\models.v1.json"
$BootstrapPath = Join-Path $ScriptRoot "bootstrap-vm.sh"
$RequiredApis = @(
    "cloudbilling.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iap.googleapis.com",
    "secretmanager.googleapis.com",
    "serviceusage.googleapis.com"
)

function Read-Required([string]$Prompt) {
    do { $value = (Read-Host $Prompt).Trim() } while (-not $value)
    return $value
}

function Confirm-Yes([string]$Prompt) {
    return (Read-Host "$Prompt [y/N]").Trim() -match '^(?i:y|yes)$'
}

function Invoke-Gcloud {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    & gcloud @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "gcloud failed ($LASTEXITCODE): gcloud $($Arguments -join ' ')"
    }
}

function Test-GcloudResource([string[]]$Arguments) {
    & gcloud @Arguments *> $null
    return $LASTEXITCODE -eq 0
}

function Add-PathDirectory([string]$Directory) {
    if ($Directory -and (Test-Path -LiteralPath $Directory) -and
        -not (($env:PATH -split ';') -contains $Directory)) {
        $env:PATH = "$Directory;$env:PATH"
    }
}

function Ensure-Gcloud {
    if (Get-Command gcloud -ErrorAction SilentlyContinue) { return }
    if (-not $InstallMissingCli -and -not (Confirm-Yes "Google Cloud CLI is missing. Install the signed Google.CloudSDK package with winget?")) {
        throw "Install Google Cloud CLI from https://cloud.google.com/sdk/docs/install and rerun."
    }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is unavailable. Install Google Cloud CLI from the official Google documentation."
    }
    & winget install --id Google.CloudSDK --exact --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { throw "Google Cloud CLI installation failed." }
    Add-PathDirectory "${env:ProgramFiles(x86)}\Google\Cloud SDK\google-cloud-sdk\bin"
    Add-PathDirectory "$env:ProgramFiles\Google\Cloud SDK\google-cloud-sdk\bin"
    if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
        throw "Google Cloud CLI was installed but this terminal cannot find gcloud. Open a new PowerShell and rerun."
    }
}

function Ensure-Hf {
    if (Get-Command hf -ErrorAction SilentlyContinue) { return }
    if (-not $InstallMissingCli -and -not (Confirm-Yes "Hugging Face CLI is missing. Install huggingface_hub 1.7.1 for the current user?")) {
        throw "Install the official hf CLI and rerun."
    }
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw "Python and winget are unavailable. Install Python 3.12, then rerun."
        }
        & winget install --id Python.Python.3.12 --exact --accept-package-agreements --accept-source-agreements
        if ($LASTEXITCODE -ne 0) { throw "Python installation failed." }
    }
    & py -m pip install --user --upgrade "huggingface_hub==1.7.1"
    if ($LASTEXITCODE -ne 0) { throw "Hugging Face CLI installation failed." }
    $userBase = (& py -c "import site; print(site.USER_BASE)").Trim()
    $hfCommand = Get-ChildItem -LiteralPath $userBase -Filter "hf.exe" -Recurse -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($hfCommand) { Add-PathDirectory $hfCommand.DirectoryName }
    if (-not (Get-Command hf -ErrorAction SilentlyContinue)) {
        throw "hf was installed but this terminal cannot find it. Open a new PowerShell and rerun."
    }
}

if (-not (Test-Path -LiteralPath $ManifestPath) -or -not (Test-Path -LiteralPath $BootstrapPath)) {
    throw "Run this script from a complete 9miho-release checkout; cloud files are missing."
}

$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
$knownBundles = @($manifest.bundles.PSObject.Properties.Name)
$unknownBundles = @($Bundles | Where-Object { $_ -notin $knownBundles })
if ($unknownBundles.Count -gt 0) {
    throw "Unknown model bundle(s): $($unknownBundles -join ', ')"
}
if ($Bundles.Count -eq 0) { throw "Select at least one model bundle." }
if ($NamePrefix -notmatch '^[a-z][-a-z0-9]{0,22}$') {
    throw "NamePrefix must be a lowercase GCP resource prefix (1-23 characters); derived service-account IDs must fit GCP's 30-character limit."
}

if (-not $ProjectId) { $ProjectId = Read-Required "Google Cloud project ID" }
if (-not $Zone) { $Zone = Read-Required "Compute zone (for example asia-east1-a)" }
if ($ProjectId -notmatch '^[a-z][a-z0-9-]{4,28}[a-z0-9]$') { throw "Invalid Google Cloud project ID." }
if ($Zone -notmatch '^([a-z]+-[a-z0-9]+[0-9])-[a-z]$') { throw "Invalid Compute Engine zone." }
$Region = $Matches[1]

if (-not $CloudKitRevision) {
    $commit = Invoke-RestMethod -Headers @{ "User-Agent" = "9miho-cloud-setup" } `
        -Uri "https://api.github.com/repos/KumihoIO/9miho-release/commits/main"
    $CloudKitRevision = [string]$commit.sha
}
if ($CloudKitRevision -notmatch '^[0-9a-f]{40}$') {
    throw "CloudKitRevision must be an immutable lowercase 40-character commit."
}

$InstanceName = "$NamePrefix-worker"
$ModelDiskName = "$NamePrefix-models"
$ServiceAccountName = "$NamePrefix-worker"
$ServiceAccountEmail = "$ServiceAccountName@$ProjectId.iam.gserviceaccount.com"
$SecretName = "$NamePrefix-huggingface-token"
$NetworkName = "$NamePrefix-network"
$SubnetName = "$NamePrefix-subnet"
$RouterName = "$NamePrefix-router"
$NatName = "$NamePrefix-nat"
$FirewallName = "$NamePrefix-iap-ssh"
$BundleBytes = 0L
foreach ($bundle in $Bundles) { $BundleBytes += [long]$manifest.bundles.$bundle.estimated_download_bytes }
$BundleGiB = [Math]::Round($BundleBytes / 1GB, 1)

Write-Host ""
Write-Host "9miho public GCP ComfyUI plan" -ForegroundColor Cyan
Write-Host "  Project / zone       $ProjectId / $Zone"
Write-Host "  VM                   $InstanceName ($MachineType, $ProvisioningModel)"
Write-Host "  Disks                boot ${BootDiskGb}GB, persistent models ${ModelDiskGb}GB"
Write-Host "  Bundles              $($Bundles -join ', ') (~${BundleGiB} GiB download)"
Write-Host "  Network              private VM, Cloud NAT, IAP-only SSH"
Write-Host "  Cloud kit revision   $CloudKitRevision"
Write-Host "  APIs                 $($RequiredApis -join ', ')"
Write-Host ""
Write-Warning "Creating the VM starts compute billing immediately. First boot powers it off after provisioning. Persistent disk and retained resources remain billable while stopped."

foreach ($bundle in $Bundles) {
    $entry = $manifest.bundles.$bundle
    if ($entry.gated) {
        Write-Host "Review and accept the publisher terms for ${bundle}:" -ForegroundColor Yellow
        @($entry.license_urls) | ForEach-Object { Write-Host "  $_" }
    }
}

if ($PlanOnly) {
    Write-Host "PlanOnly: no authentication or cloud resource was changed."
    return
}
if ((Read-Host "Type the project ID to authorize these writes").Trim() -ne $ProjectId) {
    throw "Confirmation did not match the project ID; no cloud write was started."
}
foreach ($bundle in $Bundles) {
    if ($manifest.bundles.$bundle.gated -and
        (Read-Host "Type '$bundle' to record acceptance of its publisher terms").Trim() -cne $bundle) {
        throw "Publisher terms were not accepted for $bundle; no cloud write was started."
    }
}

Ensure-Gcloud
Ensure-Hf

$activeAccount = (& gcloud auth list --filter=status:ACTIVE --format='value(account)').Trim()
if (-not $activeAccount) {
    Invoke-Gcloud auth login
    $activeAccount = (& gcloud auth list --filter=status:ACTIVE --format='value(account)').Trim()
}
if (-not $activeAccount) { throw "No active gcloud account." }
Write-Host "Active Google account: $activeAccount"

& hf auth whoami *> $null
if ($LASTEXITCODE -ne 0) { & hf auth login }
if ($LASTEXITCODE -ne 0) { throw "Hugging Face authentication failed." }

Invoke-Gcloud services enable @RequiredApis --project $ProjectId

$billingEnabled = (& gcloud billing projects describe $ProjectId --format='value(billingEnabled)' 2>$null).Trim()
if ($billingEnabled.ToLowerInvariant() -ne "true") { throw "Billing is not enabled for project $ProjectId." }

function Assert-ResourceAbsent {
    param([string]$Label, [string[]]$Arguments)
    if (Test-GcloudResource $Arguments) {
        throw "$Label already exists. This installer will not reuse or mutate same-name resources; choose another NamePrefix."
    }
}

function Invoke-GcloudCleanup {
    param([string]$Label, [string[]]$Arguments)
    & gcloud @Arguments *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Automatic cleanup failed for $Label. Run teardown.ps1 or inspect it manually."
    }
}

function Get-GcloudJson {
    param([string[]]$Arguments)
    $raw = & gcloud @Arguments --format json 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $raw) { return $null }
    try { return ($raw | ConvertFrom-Json) } catch { return $null }
}

function Test-OwnedDescription($Resource, [string]$Expected) {
    return ($null -ne $Resource -and
        $Resource.PSObject.Properties.Name -contains "description" -and
        [string]$Resource.description -ceq $Expected)
}

function Test-OwnedLabel($Resource, [string]$SetupId) {
    return ($null -ne $Resource -and
        $Resource.PSObject.Properties.Name -contains "labels" -and
        $null -ne $Resource.labels -and
        $Resource.labels.PSObject.Properties.Name -contains "setup-id" -and
        [string]$Resource.labels.'setup-id' -ceq $SetupId)
}

Assert-ResourceAbsent "VM $InstanceName" @("compute", "instances", "describe", $InstanceName, "--project", $ProjectId, "--zone", $Zone)
Assert-ResourceAbsent "Disk $ModelDiskName" @("compute", "disks", "describe", $ModelDiskName, "--project", $ProjectId, "--zone", $Zone)
Assert-ResourceAbsent "Service account $ServiceAccountEmail" @("iam", "service-accounts", "describe", $ServiceAccountEmail, "--project", $ProjectId)
Assert-ResourceAbsent "Secret $SecretName" @("secrets", "describe", $SecretName, "--project", $ProjectId)
Assert-ResourceAbsent "Network $NetworkName" @("compute", "networks", "describe", $NetworkName, "--project", $ProjectId)
Assert-ResourceAbsent "Subnet $SubnetName" @("compute", "networks", "subnets", "describe", $SubnetName, "--project", $ProjectId, "--region", $Region)
Assert-ResourceAbsent "Firewall $FirewallName" @("compute", "firewall-rules", "describe", $FirewallName, "--project", $ProjectId)
Assert-ResourceAbsent "Router $RouterName" @("compute", "routers", "describe", $RouterName, "--project", $ProjectId, "--region", $Region)
Assert-ResourceAbsent "NAT $NatName" @("compute", "routers", "nats", "describe", $NatName, "--project", $ProjectId, "--region", $Region, "--router", $RouterName)

$SetupId = [Guid]::NewGuid().ToString("N")
$OwnerDescription = "Managed-by-9miho-public-kit:$SetupId"
$created = @{
    ServiceAccount = $false
    Secret = $false
    Network = $false
    Subnet = $false
    Firewall = $false
    Router = $false
    Nat = $false
    Instance = $false
    Disk = $false
}
try {
    Invoke-Gcloud iam service-accounts create $ServiceAccountName --project $ProjectId `
        --display-name "9miho ComfyUI worker" `
        --description $OwnerDescription
    $created.ServiceAccount = $true
    Invoke-Gcloud secrets create $SecretName --project $ProjectId `
        --replication-policy automatic `
        --labels "managed-by=9miho-public-kit,setup-id=$SetupId"
    $created.Secret = $true
    Write-Host "Adding the active hf token to Secret Manager without printing it..."
    & hf auth token | & gcloud secrets versions add $SecretName --project $ProjectId --data-file=-
    if ($LASTEXITCODE -ne 0) { throw "Could not add the Hugging Face token to Secret Manager." }
    Invoke-Gcloud secrets add-iam-policy-binding $SecretName --project $ProjectId `
        --member "serviceAccount:$ServiceAccountEmail" --role roles/secretmanager.secretAccessor

    Invoke-Gcloud compute networks create $NetworkName --project $ProjectId `
        --subnet-mode custom --description $OwnerDescription
    $created.Network = $true
    Invoke-Gcloud compute networks subnets create $SubnetName --project $ProjectId --region $Region `
        --network $NetworkName --range 10.90.0.0/24 --enable-private-ip-google-access `
        --description $OwnerDescription
    $created.Subnet = $true
    Invoke-Gcloud compute firewall-rules create $FirewallName --project $ProjectId `
        --network $NetworkName --direction INGRESS --action ALLOW --rules tcp:22 `
        --source-ranges 35.235.240.0/20 --target-service-accounts $ServiceAccountEmail `
        --description $OwnerDescription
    $created.Firewall = $true
    Invoke-Gcloud compute routers create $RouterName --project $ProjectId --region $Region `
        --network $NetworkName --description $OwnerDescription
    $created.Router = $true
    Invoke-Gcloud compute routers nats create $NatName --project $ProjectId --region $Region `
        --router $RouterName --auto-allocate-nat-external-ips --nat-all-subnet-ip-ranges
    $created.Nat = $true
    $createArgs = @(
    "compute", "instances", "create", $InstanceName,
    "--project", $ProjectId,
    "--zone", $Zone,
    "--machine-type", $MachineType,
    "--network-interface", "subnet=$SubnetName,no-address",
    "--service-account", $ServiceAccountEmail,
    "--scopes", "https://www.googleapis.com/auth/cloud-platform",
    "--image-family", "common-cu129-ubuntu-2404-nvidia-580",
    "--image-project", "deeplearning-platform-release",
    "--boot-disk-size", "${BootDiskGb}GB",
    "--boot-disk-type", "hyperdisk-balanced",
    "--create-disk", "name=$ModelDiskName,description=$OwnerDescription,device-name=$ModelDiskName,size=${ModelDiskGb}GB,type=hyperdisk-balanced,mode=rw,auto-delete=no",
    "--maintenance-policy", "TERMINATE",
    "--metadata", "9miho-model-device=$ModelDiskName,9miho-format-new-model-disk=1,9miho-hf-secret=$SecretName,9miho-cloud-kit-revision=$CloudKitRevision,9miho-model-bundles=$($Bundles -join ','),9miho-license-bundles=$($Bundles -join ','),9miho-max-runtime-minutes=$MaxRuntimeMinutes",
    "--metadata-from-file", "startup-script=$BootstrapPath",
    "--labels", "app=9miho-cloud,managed-by=9miho-public-kit,setup-id=$SetupId"
    )
    if ($ProvisioningModel -eq "SPOT") {
        $createArgs += @("--provisioning-model", "SPOT", "--instance-termination-action", "STOP", "--no-restart-on-failure")
    }
    Invoke-Gcloud @createArgs
    $created.Instance = $true
    $created.Disk = $true
    Invoke-Gcloud compute disks add-labels $ModelDiskName --project $ProjectId --zone $Zone `
        --labels "app=9miho-cloud,managed-by=9miho-public-kit,setup-id=$SetupId"
} catch {
    $setupError = $_.Exception.Message
    if (-not $created.ServiceAccount) {
        $resource = Get-GcloudJson @("iam", "service-accounts", "describe", $ServiceAccountEmail, "--project", $ProjectId)
        $created.ServiceAccount = Test-OwnedDescription $resource $OwnerDescription
    }
    if (-not $created.Secret) {
        $resource = Get-GcloudJson @("secrets", "describe", $SecretName, "--project", $ProjectId)
        $created.Secret = Test-OwnedLabel $resource $SetupId
    }
    if (-not $created.Network) {
        $resource = Get-GcloudJson @("compute", "networks", "describe", $NetworkName, "--project", $ProjectId)
        $created.Network = Test-OwnedDescription $resource $OwnerDescription
    }
    if (-not $created.Subnet) {
        $resource = Get-GcloudJson @("compute", "networks", "subnets", "describe", $SubnetName, "--project", $ProjectId, "--region", $Region)
        $created.Subnet = Test-OwnedDescription $resource $OwnerDescription
    }
    if (-not $created.Firewall) {
        $resource = Get-GcloudJson @("compute", "firewall-rules", "describe", $FirewallName, "--project", $ProjectId)
        $created.Firewall = Test-OwnedDescription $resource $OwnerDescription
    }
    if (-not $created.Router) {
        $resource = Get-GcloudJson @("compute", "routers", "describe", $RouterName, "--project", $ProjectId, "--region", $Region)
        $created.Router = Test-OwnedDescription $resource $OwnerDescription
    }
    if (-not $created.Nat -and $created.Router) {
        $resource = Get-GcloudJson @("compute", "routers", "nats", "describe", $NatName, "--project", $ProjectId, "--region", $Region, "--router", $RouterName)
        $created.Nat = $null -ne $resource
    }
    if (-not $created.Instance) {
        $resource = Get-GcloudJson @("compute", "instances", "describe", $InstanceName, "--project", $ProjectId, "--zone", $Zone)
        $created.Instance = Test-OwnedLabel $resource $SetupId
    }
    if (-not $created.Disk) {
        $resource = Get-GcloudJson @("compute", "disks", "describe", $ModelDiskName, "--project", $ProjectId, "--zone", $Zone)
        $created.Disk = (Test-OwnedDescription $resource $OwnerDescription) -or
            (Test-OwnedLabel $resource $SetupId)
    }
    Write-Warning "GCP setup failed. Removing only resources created by this invocation."
    if ($created.Instance) {
        Invoke-GcloudCleanup "VM $InstanceName" @("compute", "instances", "delete", $InstanceName, "--project", $ProjectId, "--zone", $Zone, "--quiet")
    }
    if ($created.Disk) {
        Invoke-GcloudCleanup "disk $ModelDiskName" @("compute", "disks", "delete", $ModelDiskName, "--project", $ProjectId, "--zone", $Zone, "--quiet")
    }
    if ($created.Nat) {
        Invoke-GcloudCleanup "NAT $NatName" @("compute", "routers", "nats", "delete", $NatName, "--project", $ProjectId, "--region", $Region, "--router", $RouterName, "--quiet")
    }
    if ($created.Router) {
        Invoke-GcloudCleanup "router $RouterName" @("compute", "routers", "delete", $RouterName, "--project", $ProjectId, "--region", $Region, "--quiet")
    }
    if ($created.Firewall) {
        Invoke-GcloudCleanup "firewall $FirewallName" @("compute", "firewall-rules", "delete", $FirewallName, "--project", $ProjectId, "--quiet")
    }
    if ($created.Subnet) {
        Invoke-GcloudCleanup "subnet $SubnetName" @("compute", "networks", "subnets", "delete", $SubnetName, "--project", $ProjectId, "--region", $Region, "--quiet")
    }
    if ($created.Network) {
        Invoke-GcloudCleanup "network $NetworkName" @("compute", "networks", "delete", $NetworkName, "--project", $ProjectId, "--quiet")
    }
    if ($created.Secret) {
        Invoke-GcloudCleanup "secret $SecretName" @("secrets", "delete", $SecretName, "--project", $ProjectId, "--quiet")
    }
    if ($created.ServiceAccount) {
        Invoke-GcloudCleanup "service account $ServiceAccountEmail" @("iam", "service-accounts", "delete", $ServiceAccountEmail, "--project", $ProjectId, "--quiet")
    }
    throw "GCP setup failed after best-effort rollback: $setupError"
}

& gcloud projects add-iam-policy-binding $ProjectId `
    --member "user:$activeAccount" --role roles/iap.tunnelResourceAccessor "--condition=None"
if ($LASTEXITCODE -ne 0) {
    Write-Warning "VM setup succeeded, but the active account still needs roles/iap.tunnelResourceAccessor before opening the IAP tunnel."
}

Write-Host ""
Write-Host "VM creation started. The first boot installs and verifies ComfyUI/models, then powers off." -ForegroundColor Green
Write-Host "Serial log:"
Write-Host "  gcloud compute instances get-serial-port-output $InstanceName --project $ProjectId --zone $Zone"
Write-Host "After it stops, open ComfyUI with:"
Write-Host "  .\cloud\gcp\open-tunnel.ps1 -ProjectId $ProjectId -Zone $Zone -NamePrefix $NamePrefix -StartIfStopped"
Write-Host "Stop compute explicitly with:"
Write-Host "  .\cloud\gcp\stop-vm.ps1 -ProjectId $ProjectId -Zone $Zone -NamePrefix $NamePrefix"
