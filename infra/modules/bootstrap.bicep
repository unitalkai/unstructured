param location string
param vmName string
param enableTunnel bool = false
param bootstrapRevision string = 'terra-model-20261210'
@allowed([
  ''
  'prepare'
  'activate'
  'finish'
])
param proxyPhase string = ''

var baseBootstrapScript = enableTunnel
  ? '${loadTextContent('../scripts/bootstrap.sh')}\n${loadTextContent('../scripts/cloudflared-bootstrap.sh')}'
  : loadTextContent('../scripts/bootstrap.sh')
var bootstrapScript = proxyPhase == 'prepare'
  ? '${baseBootstrapScript}\n${loadTextContent('../scripts/proxy-prepare.sh')}'
  : proxyPhase == 'activate'
    ? '${baseBootstrapScript}\n${loadTextContent('../scripts/proxy-activate.sh')}\n${loadTextContent('../scripts/proxy-finish.sh')}'
    : proxyPhase == 'finish'
      ? '${baseBootstrapScript}\n${loadTextContent('../scripts/proxy-finish.sh')}'
      : baseBootstrapScript

resource vm 'Microsoft.Compute/virtualMachines@2026-04-01' existing = {
  name: vmName
}

resource bootstrap 'Microsoft.Compute/virtualMachines/extensions@2026-04-01' = {
  parent: vm
  name: 'bootstrap-container'
  location: location
  properties: {
    publisher: 'Microsoft.Azure.Extensions'
    type: 'CustomScript'
    typeHandlerVersion: '2.1'
    autoUpgradeMinorVersion: true
    forceUpdateTag: bootstrapRevision
    protectedSettings: {
      script: base64(bootstrapScript)
    }
  }
}
