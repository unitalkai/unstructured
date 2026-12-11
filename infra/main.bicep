targetScope = 'subscription'

@minLength(1)
@maxLength(64)
param environmentName string

@minLength(1)
param location string

@minLength(1)
param sessionId string

param deployedBy string

param createdAt string

param adminUsername string = 'unitalkops'

@description('Grant the VM access only after the Cloudflare tunnel token secret exists.')
param configureTunnelAccess bool = false

@secure()
param adminSshPublicKey string

@minLength(1)
param deployerObjectId string

var tags = {
  'app-onboard-skill': 'true'
  'app-onboard-session-id': sessionId
  'created-at': createdAt
  environment: environmentName
  'deployed-by': deployedBy
}

resource rg 'Microsoft.Resources/resourceGroups@2026-06-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

// ── Log Analytics ───────────────────────────────────────────────
module logAnalytics 'modules/log-analytics.bicep' = {
  name: 'log-analytics'
  scope: rg
  params: {
    location: location
    tags: tags
    logAnalyticsName: 'log-files-parser-prod-b31a'
    appInsightsName: 'appi-files-parser-prod-b31a'
  }
}

// ── Key Vault ───────────────────────────────────────────────────
module keyVault 'modules/key-vault.bicep' = {
  name: 'key-vault'
  scope: rg
  params: {
    location: location
    tags: tags
    kvName: 'kv-filesparse-prod-b31a'
  }
}

// ── VM ──────────────────────────────────────────────────────────
module vm 'modules/vm.bicep' = {
  name: 'vm'
  scope: rg
  params: {
    location: location
    tags: tags
    vmName: 'vm-files-parser-prod-b31a'
    vnetName: 'vnet-files-parser-prod-b31a'
    subnetName: 'snet-files-parser-prod-b31a'
    nsgName: 'nsg-files-parser-prod-b31a'
    nicName: 'nic-files-parser-prod-b31a'
    pipName: 'pip-files-parser-prod-b31a'
    diskName: 'osdisk-files-parser-prod-b31a'
    adminUsername: adminUsername
    adminSshPublicKey: adminSshPublicKey
  }
}

// ── ACR pull role assignment (cross-RG: ACR in unitalk-platform-shared) ──
module acrPullRole 'modules/acr-pull-role.bicep' = {
  name: 'acr-pull-role'
  scope: resourceGroup('unitalk-platform-shared')
  params: {
    vmPrincipalId: vm.outputs.vmPrincipalId
    acrName: 'crunitalkunstructuredfc843a7d'
  }
}

// Bootstrap only after the VM identity has its registry role.
module bootstrap 'modules/bootstrap.bicep' = {
  name: 'bootstrap-container'
  scope: rg
  params: {
    location: location
    vmName: vm.outputs.vmName
    enableTunnel: false
    proxyPhase: 'activate'
    bootstrapRevision: 'terra-model-20261210'
  }
  dependsOn: [
    acrPullRole
    roleAssignments
  ]
}

// ── RBAC role assignments ──────────────────────────────────────
module roleAssignments 'modules/role-assignments.bicep' = {
  name: 'role-assignments'
  scope: rg
  params: {
    kvName: 'kv-filesparse-prod-b31a'
    vmPrincipalId: vm.outputs.vmPrincipalId
    deployerObjectId: deployerObjectId
    configureTunnelAccess: configureTunnelAccess
  }
}
