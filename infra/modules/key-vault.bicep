param location string
param tags object
param kvName string

resource kv 'Microsoft.KeyVault/vaults@2026-05-15' = {
  name: kvName
  location: location
  tags: tags
  properties: {
    sku: { family: 'A', name: 'standard' }
    tenantId: subscription().tenantId
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    networkAcls: { defaultAction: 'Allow', bypass: 'AzureServices' }
  }
}

output kvName string = kv.name
output kvId string = kv.id
