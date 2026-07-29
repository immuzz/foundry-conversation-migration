# Provisions two Microsoft Foundry projects in different regions so the
# conversation export/import path can be exercised end to end.
#
# Uses explicit ARM PUTs rather than `az cognitiveservices account create`
# because tenant policy (safe secrets standard) requires disableLocalAuth,
# which the convenience command does not expose.
#
# Run:  powershell -ExecutionPolicy Bypass -File provision.ps1 -Subscription <sub-id>

param(
    [Parameter(Mandatory = $true)]
    [string]$Subscription,
    [string]$SourceRegion = "eastus2",
    [string]$TargetRegion = "swedencentral",
    [string]$Model        = "gpt-5-mini",
    [string]$ModelVersion = "2025-08-07",
    [string]$Suffix       = (Get-Random -Minimum 10000 -Maximum 99999),
    [string]$SourceName   = "",
    [string]$TargetName   = ""
)

$ErrorActionPreference = "Stop"
$ApiVersion = "2025-04-01-preview"

az account set --subscription $Subscription

function Invoke-Arm {
    param($Uri, $Body)
    $tmp = New-TemporaryFile
    ($Body | ConvertTo-Json -Depth 20) | Set-Content -Path $tmp -Encoding utf8
    try {
        az rest --method put --uri $Uri --body "@$tmp" --headers "Content-Type=application/json" -o none
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

function Wait-ForState {
    param($Uri, $Label)
    for ($i = 0; $i -lt 60; $i++) {
        $state = (az rest --method get --uri $Uri -o json 2>$null | ConvertFrom-Json).properties.provisioningState
        if ($state -eq "Succeeded") { Write-Host "  $Label ready"; return }
        if ($state -in @("Failed", "Canceled")) { throw "$Label provisioning $state" }
        Start-Sleep -Seconds 10
    }
    throw "$Label timed out"
}

function New-FoundryProject {
    param($Rg, $Region, $Name)

    Write-Host "[$Name] resource group in $Region"
    az group create -n $Rg -l $Region -o none

    $base = "https://management.azure.com/subscriptions/$Subscription/resourceGroups/$Rg/providers/Microsoft.CognitiveServices/accounts/$Name"
    $accountUri = "$base" + "?api-version=$ApiVersion"

    Write-Host "[$Name] Foundry account"
    Invoke-Arm -Uri $accountUri -Body @{
        location = $Region
        kind     = "AIServices"
        sku      = @{ name = "S0" }
        identity = @{ type = "SystemAssigned" }
        properties = @{
            customSubDomainName    = $Name
            disableLocalAuth       = $true
            allowProjectManagement = $true
            publicNetworkAccess    = "Enabled"
        }
    }
    Wait-ForState -Uri $accountUri -Label "account $Name"

    $projectUri = "$base/projects/proj" + "?api-version=$ApiVersion"

    Write-Host "[$Name] project"
    Invoke-Arm -Uri $projectUri -Body @{
        location   = $Region
        identity   = @{ type = "SystemAssigned" }
        properties = @{}
    }
    Wait-ForState -Uri $projectUri -Label "project $Name/proj"

    Write-Host "[$Name] model deployment $Model ($ModelVersion)"
    az cognitiveservices account deployment create `
        --name $Name --resource-group $Rg `
        --deployment-name $Model --model-name $Model --model-version $ModelVersion `
        --model-format OpenAI --sku-capacity 10 --sku-name GlobalStandard -o none

    return "https://$Name.services.ai.azure.com/api/projects/proj"
}

$srcName = if ($SourceName) { $SourceName } else { "fdrysrc$Suffix" }
$dstName = if ($TargetName) { $TargetName } else { "fdrydst$Suffix" }
$srcRg   = "foundry-convtest-$SourceRegion"
$dstRg   = "foundry-convtest-$TargetRegion"

$source = New-FoundryProject -Rg $srcRg -Region $SourceRegion -Name $srcName
$target = New-FoundryProject -Rg $dstRg -Region $TargetRegion -Name $dstName

# Give the signed-in user data-plane access to both projects.
# Note: this tenant has no "Azure AI User" role definition; "Azure AI Developer"
# plus "Cognitive Services User" cover the agents/conversations data plane.
$oid = az ad signed-in-user show --query id -o tsv
foreach ($rg in @($srcRg, $dstRg)) {
    $scope = az group show -n $rg --query id -o tsv
    foreach ($role in @("Azure AI Developer", "Cognitive Services User", "Cognitive Services OpenAI User")) {
        az role assignment create --assignee-object-id $oid `
            --assignee-principal-type User --role $role `
            --scope $scope -o none 2>$null
    }
}

[pscustomobject]@{
    source_endpoint = $source
    target_endpoint = $target
    source_account  = $srcName
    target_account  = $dstName
    source_region   = $SourceRegion
    target_region   = $TargetRegion
    source_rg       = $srcRg
    target_rg       = $dstRg
} | ConvertTo-Json | Tee-Object -FilePath endpoints.json

Write-Host "`nProvisioned. Endpoints written to endpoints.json"
