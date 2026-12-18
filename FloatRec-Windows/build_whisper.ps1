# 編譯 whisper.cpp 的 whisper-server（Vulkan：AMD／NVIDIA／Intel 顯示卡都能用），輸出到 whisper/
# 需要：Visual Studio 2022 Build Tools（C++）、CMake、Vulkan SDK、git
#   winget install Kitware.CMake KhronosGroup.VulkanSDK
#   winget install Microsoft.VisualStudio.2022.BuildTools --override "--quiet --wait --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
# 不用 $ErrorActionPreference = "Stop"：PowerShell 5.1 會把 cmake/git 寫到 stderr 的警告當成錯誤，改看結束碼
$ver = "v1.9.6"
$src = "$PSScriptRoot\build\whisper.cpp"
$out = "$PSScriptRoot\whisper"

# 剛裝完工具、終端機還沒重開時，PATH 和 VULKAN_SDK 還沒更新
if (-not $env:VULKAN_SDK) { $env:VULKAN_SDK = [Environment]::GetEnvironmentVariable("VULKAN_SDK", "Machine") }
$env:Path += ";$env:ProgramFiles\CMake\bin"

if (-not (Test-Path $src)) {
    git clone --depth 1 --branch $ver https://github.com/ggml-org/whisper.cpp $src
    if ($LASTEXITCODE) { exit 1 }
}
# BACKEND_DL + CPU_ALL_VARIANTS：顯示卡後端載入失敗（沒驅動）就自動改用 CPU，CPU 版也會挑這台 CPU 支援的最快指令集
cmake -S $src -B "$src\build" -DGGML_VULKAN=ON -DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON `
    -DBUILD_SHARED_LIBS=ON -DWHISPER_BUILD_TESTS=OFF -DWHISPER_SDL2=OFF
if ($LASTEXITCODE) { exit 1 }
cmake --build "$src\build" --config Release -j
if ($LASTEXITCODE) { exit 1 }

New-Item -ItemType Directory -Force $out | Out-Null
Copy-Item "$src\build\bin\Release\whisper-server.exe", "$src\build\bin\Release\*.dll" $out -ErrorAction Stop
# whisper.cpp 需要 Visual C++ 執行環境；一起放進去，沒裝 VC++ Redistributable 的電腦也能用
Copy-Item "$env:SystemRoot\System32\msvcp140.dll", "$env:SystemRoot\System32\vcruntime140.dll", "$env:SystemRoot\System32\vcruntime140_1.dll" $out -ErrorAction Stop
Get-ChildItem $out | Select-Object Name, Length
