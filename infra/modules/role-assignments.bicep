param kvName string
param vmPrincipalId string
param deployerObjectId string
param configureTunnelAccess bool

// ── Key Vault ──────────────────────────────────────────────────
resource kv 'Microsoft.KeyVault/vaults@2026-05-15' existing = {
  name: kvName
}

// ── Key Vault Secrets Officer for deployer ────────────────────
// Allows deploying user to write the Cloudflare tunnel credential post-deploy.
resource kvSecretsOfficer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(kv.id, deployerObjectId, 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7')
  scope: kv
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7')
    principalId: deployerObjectId
    principalType: 'User'
  }
}

// Do not grant the VM access to other secrets, including the test client key.
// The token secret must exist before this conditional assignment is enabled.
resource tunnelToken 'Microsoft.KeyVault/vaults/secrets@2026-05-15' existing = {
  parent: kv
  name: 'cloudflare-tunnel-token'
}

resource kvSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (configureTunnelAccess) {
  name: guid(tunnelToken.id, vmPrincipalId, '4633458b-17de-408a-b874-0445c86b69e6')
  scope: tunnelToken
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
    principalId: vmPrincipalId
    principalType: 'ServicePrincipal'
  }
}
