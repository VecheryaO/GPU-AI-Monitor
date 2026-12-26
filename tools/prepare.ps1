$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
New-Item -ItemType Directory -Path runtime,desktop/sdk -Force | Out-Null
Invoke-WebRequest 'https://www.python.org/ftp/python/3.13.14/python-3.13.14-embed-amd64.zip' -OutFile runtime/python-embed.zip
Expand-Archive runtime/python-embed.zip runtime -Force
Invoke-WebRequest 'https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/1.0.4258.31/microsoft.web.webview2.1.0.4258.31.nupkg' -OutFile desktop/sdk/webview2.zip
if ((Get-FileHash desktop/sdk/webview2.zip -Algorithm SHA256).Hash -ne '56F7F4B8BF9AEE4B8EFEFBBDD4F67D5F74EBD1B100ED0806DA71BF76AF481AA9') {
    throw 'Unexpected WebView2 SDK checksum'
}
Expand-Archive desktop/sdk/webview2.zip desktop/sdk/package -Force
Copy-Item desktop/sdk/package/lib/net462/Microsoft.Web.WebView2.Core.dll desktop/
Copy-Item desktop/sdk/package/lib/net462/Microsoft.Web.WebView2.WinForms.dll desktop/
Copy-Item desktop/sdk/package/runtimes/win-x64/native/WebView2Loader.dll desktop/
