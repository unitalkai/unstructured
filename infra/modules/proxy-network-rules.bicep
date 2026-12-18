param nsgName string

resource nsg 'Microsoft.Network/networkSecurityGroups@2026-07-01' existing = {
  name: nsgName
}

resource allowHttp 'Microsoft.Network/networkSecurityGroups/securityRules@2026-07-01' = {
  parent: nsg
  name: 'AllowHttpInbound'
  properties: {
    protocol: 'Tcp'
    sourcePortRange: '*'
    destinationPortRange: '80'
    sourceAddressPrefix: '*'
    destinationAddressPrefix: '*'
    access: 'Allow'
    priority: 200
    direction: 'Inbound'
  }
}

resource allowHttps 'Microsoft.Network/networkSecurityGroups/securityRules@2026-07-01' = {
  parent: nsg
  name: 'AllowHttpsInbound'
  properties: {
    protocol: 'Tcp'
    sourcePortRange: '*'
    destinationPortRange: '443'
    sourceAddressPrefix: '*'
    destinationAddressPrefix: '*'
    access: 'Allow'
    priority: 201
    direction: 'Inbound'
  }
}
