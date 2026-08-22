[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ImageName,
    [string]$PodName = "9miho-comfy",
    [string[]]$GpuTypeIds = @("NVIDIA RTX PRO 6000 Blackwell Server Edition"),
    [ValidateSet("SECURE", "COMMUNITY")]
    [string]$CloudType = "SECURE",
    [ValidateRange(80, 2048)]
    [int]$ContainerDiskGb = 100,
    [ValidateRange(200, 65536)]
    [int]$VolumeGb = 300,
    [ValidateRange(300, 7200)]
    [int]$IdleTimeoutSeconds = 900,
    [string]$ControllerSecretName = "miho_controller_token",
    [string]$HuggingFaceSecretName = "miho_huggingface_token",
    [ValidateRange(1800, 86400)]
    [int]$MaxRuntimeSeconds = 21600,
    [switch]$Spot,
    [switch]$PlanOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$RunpodApiBase = "https://rest.runpod.io/v1"
$CredentialSchema = "io.kumiho.9miho.runpod-credential/v1"
$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$CloudRoot = Split-Path -Parent $ScriptRoot
$ManifestPath = Join-Path $CloudRoot "models\models.v1.json"

function Read-SecretText([string]$Prompt) {
    $secure = Read-Host $Prompt -AsSecureString
    $credential = [PSCredential]::new("secret", $secure)
    return $credential.GetNetworkCredential().Password
}

function New-ControllerToken {
    $bytes = [byte[]]::new(48)
    [Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
    return [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

function Confirm-Yes([string]$Prompt) {
    return (Read-Host "$Prompt [y/N]").Trim() -match '^(?i:y|yes)$'
}

if ($ImageName -notmatch '^ghcr\.io/kumihoio/9miho-runpod(?:\:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$') {
    throw "ImageName must be an official ghcr.io/kumihoio/9miho-runpod image pinned by immutable sha256 digest."
}
if ($PodName -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$') {
    throw "PodName must be 3-64 safe characters."
}
foreach ($name in @($ControllerSecretName, $HuggingFaceSecretName)) {
    if ($name -notmatch '^[A-Za-z][A-Za-z0-9_]{2,63}$') {
        throw "Runpod secret name has an invalid format: $name"
    }
}
if ($GpuTypeIds.Count -eq 0) { throw "Select at least one GPU type." }
if (-not (Test-Path -LiteralPath $ManifestPath)) {
    throw "Run this script from a complete 9miho-release checkout; the model manifest is missing."
}
$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json

$billingMode = if ($Spot) { "interruptible / Spot" } else { "on-demand" }
Write-Host ""
Write-Host "9miho Runpod Pod plan" -ForegroundColor Cyan
Write-Host "  Pod / image        $PodName / $ImageName"
Write-Host "  GPU                $($GpuTypeIds -join ', ') ($billingMode, $CloudType)"
Write-Host "  Disks              container ${ContainerDiskGb}GB; retained Pod volume ${VolumeGb}GB"
Write-Host "  Public surface     authenticated controller 9808/http only"
Write-Host "  Idle stop          ${IdleTimeoutSeconds}s after no active jobs/transfers"
Write-Host "  Hard stop          ${MaxRuntimeSeconds}s after Pod bootstrap starts"
Write-Host "  Runpod secrets     $ControllerSecretName, $HuggingFaceSecretName"
Write-Host "  Model terms"
@($manifest.bundles.'ltx23-hdr'.license_urls) | ForEach-Object { Write-Host "    $_" }
Write-Warning "Stopped Pods release GPU compute but retained Pod-volume storage remains billable."
Write-Warning "The HTTP proxy is public. The image must expose the 9miho authenticated controller, never raw ComfyUI."

if ($PlanOnly) {
    Write-Host "PlanOnly: no Runpod API call, secret, Pod, or local credential was changed."
    exit 0
}

if (-not (Get-Command Set-Clipboard -ErrorAction SilentlyContinue) -or
    -not (Get-Command Get-Clipboard -ErrorAction SilentlyContinue)) {
    throw "Clipboard commands are unavailable. Refusing to print account or controller secrets; use a supported PowerShell host."
}

$apiKey = if ($env:RUNPOD_API_KEY) {
    $env:RUNPOD_API_KEY.Trim()
} else {
    Read-SecretText "Runpod API key (input is hidden)"
}
if ($apiKey.Length -lt 16) { throw "Runpod API key is missing or too short." }
$headers = @{ Authorization = "Bearer $apiKey" }
$existingResponse = Invoke-RestMethod -Method Get -Uri "$RunpodApiBase/pods" -Headers $headers
$existingPods = if ($existingResponse.PSObject.Properties.Name -contains "pods") {
    @($existingResponse.pods)
} else {
    @($existingResponse)
}
if (@($existingPods | Where-Object { [string]$_.name -ceq $PodName }).Count -gt 0) {
    throw "A Runpod Pod named '$PodName' already exists. Refusing to reuse it; choose another PodName."
}

if ((Read-Host "Type 'ltx23-hdr' to record acceptance of all publisher terms in the selected bundle").Trim() -cne "ltx23-hdr") {
    throw "Publisher terms were not accepted; no Pod was created."
}

$controllerToken = New-ControllerToken
$bundle = $null
$createdPodId = $null
try {
Set-Clipboard -Value $controllerToken
Write-Host "A new controller token is on the clipboard."
Write-Host "Before continuing, open https://www.runpod.io/console/user/secrets and create:"
Write-Host "  $ControllerSecretName = the new controller token"
Write-Host "  $HuggingFaceSecretName = a Hugging Face token authorized for the selected gated bundles"
if (-not (Confirm-Yes "Both Runpod secrets now exist with those exact names")) {
    throw "No Pod was created. Create the two secrets and rerun setup."
}
$body = @{
    name = $PodName
    imageName = $ImageName
    cloudType = $CloudType
    computeType = "GPU"
    containerDiskInGb = $ContainerDiskGb
    volumeInGb = $VolumeGb
    volumeMountPath = "/workspace"
    gpuCount = 1
    gpuTypeIds = @($GpuTypeIds)
    gpuTypePriority = "availability"
    interruptible = $Spot.IsPresent
    locked = $false
    ports = @("9808/http")
    env = @{
        MIHO_CONTROLLER_TOKEN = "{{ RUNPOD_SECRET_$ControllerSecretName }}"
        HF_TOKEN = "{{ RUNPOD_SECRET_$HuggingFaceSecretName }}"
        MIHO_IDLE_TIMEOUT_SECONDS = [string]$IdleTimeoutSeconds
        MIHO_MAX_RUNTIME_SECONDS = [string]$MaxRuntimeSeconds
        MIHO_ACCEPTED_BUNDLES = "ltx23-hdr"
    }
}

if (-not (Confirm-Yes "Create this billable Runpod Pod now")) {
    throw "No Pod was created."
}

try {
    $pod = Invoke-RestMethod -Method Post -Uri "$RunpodApiBase/pods" `
        -Headers $headers -ContentType "application/json" `
        -Body ($body | ConvertTo-Json -Depth 8 -Compress)
} catch {
    $createError = $_.Exception.Message
    $candidate = $null
    try {
        $afterResponse = Invoke-RestMethod -Method Get -Uri "$RunpodApiBase/pods" -Headers $headers
        $afterPods = if ($afterResponse.PSObject.Properties.Name -contains "pods") {
            @($afterResponse.pods)
        } else {
            @($afterResponse)
        }
        $matches = @($afterPods | Where-Object {
            [string]$_.name -ceq $PodName -and [string]$_.imageName -ceq $ImageName
        })
        if ($matches.Count -eq 1 -and [string]$matches[0].id) { $candidate = $matches[0] }
    } catch {
        $candidate = $null
    }
    if ($candidate) {
        $stopConfirmed = $false
        try {
            Invoke-RestMethod -Method Post -Uri "$RunpodApiBase/pods/$([string]$candidate.id)/stop" `
                -Headers $headers | Out-Null
            $stopConfirmed = $true
        } catch {
            $stopConfirmed = $false
        }
        if ($stopConfirmed) {
            throw "Runpod Pod creation had an unknown outcome; the exact-name Pod was reconciled and stopped. No automatic retry was attempted: $createError"
        }
        throw "Runpod Pod creation had an unknown outcome and automatic stop could not be confirmed. Stop '$PodName' in the Runpod console now. No automatic retry was attempted: $createError"
    }
    throw "Runpod Pod creation failed. No automatic retry was attempted; inspect the Runpod console for '$PodName' before retrying: $createError"
}

$podId = [string]$pod.id
if ($podId -notmatch '^[a-z0-9][a-z0-9-]{2,63}$') {
    $invalidCandidate = $null
    try {
        $invalidResponse = Invoke-RestMethod -Method Get -Uri "$RunpodApiBase/pods" -Headers $headers
        $invalidPods = if ($invalidResponse.PSObject.Properties.Name -contains "pods") {
            @($invalidResponse.pods)
        } else {
            @($invalidResponse)
        }
        $invalidMatches = @($invalidPods | Where-Object {
            [string]$_.name -ceq $PodName -and [string]$_.imageName -ceq $ImageName
        })
        if ($invalidMatches.Count -eq 1 -and [string]$invalidMatches[0].id) {
            $invalidCandidate = $invalidMatches[0]
        }
    } catch {
        $invalidCandidate = $null
    }
    if ($invalidCandidate) {
        $invalidStopConfirmed = $false
        try {
            Invoke-RestMethod -Method Post -Uri "$RunpodApiBase/pods/$([string]$invalidCandidate.id)/stop" `
                -Headers $headers | Out-Null
            $invalidStopConfirmed = $true
        } catch {
            $invalidStopConfirmed = $false
        }
        if ($invalidStopConfirmed) {
            throw "Runpod returned no valid Pod id; the exact-name Pod was reconciled and stopped. Inspect the Runpod console before retrying."
        }
    }
    throw "Runpod returned no valid Pod id and automatic stop could not be confirmed. Stop '$PodName' in the Runpod console now before retrying."
}
$createdPodId = $podId
$endpoint = "https://$podId-9808.proxy.runpod.net"
$bundle = [ordered]@{
    schema = $CredentialSchema
    runpod_api_key = $apiKey
    controller_token = $controllerToken
} | ConvertTo-Json -Compress

Set-Clipboard -Value $bundle
Write-Host "The versioned 9miho credential bundle is now on the clipboard."
Write-Host ""
Write-Host "Runpod profile values" -ForegroundColor Green
Write-Host "  Mode           Runpod Pod"
Write-Host "  Controller URL $endpoint"
Write-Host "  Runpod Pod ID  $podId"
Write-Host "Paste the clipboard bundle into Settings > Provider profiles > Runpod deployment credential."
Write-Host "The Pod is billable now. Stop it in Runpod if image bootstrap does not become healthy."
Read-Host "After pasting the credential into 9miho, press Enter to clear the unchanged clipboard" | Out-Null
} catch {
    $deliveryError = $_.Exception.Message
    if ($createdPodId) {
        $deliveryStopConfirmed = $false
        try {
            Invoke-RestMethod -Method Post -Uri "$RunpodApiBase/pods/$createdPodId/stop" `
                -Headers $headers | Out-Null
            $deliveryStopConfirmed = $true
        } catch {
            $deliveryStopConfirmed = $false
        }
        if ($deliveryStopConfirmed) {
            throw "Runpod setup did not finish delivering the credential; Pod $createdPodId was stopped: $deliveryError"
        }
        throw "Runpod setup did not finish delivering the credential and automatic stop could not be confirmed. Stop Pod $createdPodId in the Runpod console now: $deliveryError"
    }
    throw
} finally {
    try {
        $clipboardValue = Get-Clipboard -Raw
        if ($clipboardValue -ceq $controllerToken -or
            ($bundle -and $clipboardValue -ceq $bundle)) {
            Set-Clipboard -Value ""
            Write-Host "The temporary 9miho credential was cleared from the clipboard."
        } else {
            Write-Warning "Clipboard contents changed, so setup did not overwrite them. Clear any copied credential manually if needed."
        }
    } catch {
        Write-Warning "Clipboard cleanup could not be confirmed. Clear any copied 9miho credential manually."
    }
}
