{ lib, buildGo127Module, fetchurl }:

buildGo127Module {
  pname = "lightwalletd";
  version = "0.6.0";

  src = fetchurl {
    name = "lightwalletd-0.6.0.tar.gz";
    url = "https://codeload.github.com/zcash/lightwalletd/tar.gz/e7436d2adb9ab5828eb8a27de534e16218841fc2";
    sha256 = "96e6e788a4edd618e1b17cc2de8c5ce614a1fea498e7889e86b87d354eb89f7d";
  };
  patches = [
    ../docker/lightwalletd/server.patch
    ../docker/lightwalletd/scan-start.patch
  ];
  postPatch = ''
    cp ${../docker/lightwalletd/limits.go} cmd/limits.go
    cp ${../docker/lightwalletd/limits_test.go} cmd/limits_test.go
    cp ${../docker/lightwalletd/frontend/scan_start_test.go} frontend/scan_start_test.go
  '';

  vendorHash = "sha256-2KpD00TVVwUd+rRsk584OuhFKd2sLnqtBaivqNnCWo0=";
  subPackages = [ "." ];
  env.CGO_ENABLED = "0";
  ldflags = [
    "-s" "-w"
    "-X github.com/zcash/lightwalletd/common.Version=v0.6.0"
    "-X github.com/zcash/lightwalletd/common.GitCommit=e7436d2adb9ab5828eb8a27de534e16218841fc2"
  ];
  # Match the focused, local Go tests run by the Docker build.
  checkPhase = ''
    runHook preCheck
    go test -run '^TestZovereign' ./cmd ./frontend
    runHook postCheck
  '';

  meta = {
    description = "Zcash compact-block gRPC server";
    homepage = "https://github.com/zcash/lightwalletd";
    license = lib.licenses.mit;
    mainProgram = "lightwalletd";
    platforms = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
  };
}
