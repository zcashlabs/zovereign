{ lib, rustPlatform, fetchurl, stdenv }:

rustPlatform.buildRustPackage {
  pname = "zakura";
  version = "1.9.0";

  src = fetchurl {
    name = "zakura-1.9.0.tar.gz";
    url = "https://codeload.github.com/zakura-core/zakura/tar.gz/78aecf4bb194228c1c6c636383ce4ca105e4a090";
    hash = "sha256-X92kM2ipjKFyYBqSUErCz0pohWIfhno3vDaT4LdRKPo=";
  };
  cargoHash = "sha256-E1pnERxY9bAMrYl2HqywpHklEydPpRIQsJnzxmAjdhw=";

  cargoBuildFlags = [ "--package" "zakura" "--bin" "zakurad" ];
  buildFeatures = lib.optional stdenv.hostPlatform.isx86_64 "portable";
  # Upstream's full suite exercises the blockchain/network. The packaged runtime
  # is checked with local snapshots and real-binary smoke tests by .#test.
  doCheck = false;

  meta = {
    description = "Zakura Zcash full node";
    homepage = "https://github.com/zakura-core/zakura";
    license = with lib.licenses; [ mit asl20 ];
    mainProgram = "zakurad";
    platforms = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
  };
}
