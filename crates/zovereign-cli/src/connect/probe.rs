//! A wallet-side gRPC check which runs without Docker, the wallet helper, or a seed.
use anyhow::{ensure, Context, Result};
use http::{uri::PathAndQuery, Uri};
use prost::Message;
use serde_json::{json, Value};
use std::{net::IpAddr, time::Duration};
use tonic::{
    client::Grpc,
    transport::{Channel, ClientTlsConfig, Endpoint},
    Request,
};
use tonic_prost::ProstCodec;

// Wire-compatible field projections from lightwallet-protocol's service.proto and
// compact_formats.proto. Unknown fields (including transactions) are skipped by prost.
#[derive(Clone, PartialEq, Message)]
struct Empty {}
#[derive(Clone, PartialEq, Message)]
struct LightdInfo {
    #[prost(string, tag = "4")]
    chain: String,
    #[prost(uint64, tag = "7")]
    height: u64,
    #[prost(uint64, tag = "12")]
    estimated: u64,
}
#[derive(Clone, PartialEq, Message)]
struct BlockId {
    #[prost(uint64, tag = "1")]
    height: u64,
}
#[derive(Clone, PartialEq, Message)]
struct Block {
    #[prost(uint64, tag = "2")]
    height: u64,
    #[prost(bytes = "vec", tag = "3")]
    hash: Vec<u8>,
}

fn endpoint(address: &str) -> Result<(Endpoint, bool)> {
    let uri: Uri = address
        .parse()
        .context("Enter a complete http:// or https:// wallet endpoint")?;
    let authority = uri.authority().context("Missing endpoint host")?;
    ensure!(
        !authority.as_str().contains('@')
            && uri.query().is_none()
            && matches!(uri.path(), "" | "/"),
        "A wallet endpoint must contain only a scheme, host and optional port"
    );
    let secure = uri.scheme_str() == Some("https");
    let host = authority.host().trim_matches(['[', ']']);
    ensure!(
        secure
            || (uri.scheme_str() == Some("http")
                && host.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback())),
        "Plaintext wallet tests require a numeric loopback address. Use HTTPS for another device"
    );
    let mut endpoint = Endpoint::from(uri)
        .connect_timeout(Duration::from_secs(6))
        .timeout(Duration::from_secs(10));
    if secure {
        endpoint = endpoint.tls_config(ClientTlsConfig::new().with_native_roots())?;
    }
    Ok((endpoint, secure))
}

#[derive(Debug, serde::Serialize)]
struct WalletLimits {
    max_active_rpcs: u16,
    max_block_scans: u16,
}

impl WalletLimits {
    fn reported(headers: &tonic::metadata::MetadataMap) -> Result<Option<Self>> {
        fn number(
            headers: &tonic::metadata::MetadataMap,
            name: &'static str,
        ) -> Result<Option<u16>> {
            let mut values = headers.get_all(name).iter();
            let Some(value) = values.next() else {
                return Ok(None);
            };
            ensure!(
                values.next().is_none(),
                "Duplicate wallet concurrency metadata"
            );
            Ok(Some(
                value
                    .to_str()?
                    .parse()
                    .context("Invalid wallet concurrency limit")?,
            ))
        }
        match (
            number(headers, "x-zovereign-max-active-rpcs")?,
            number(headers, "x-zovereign-max-block-scans")?,
        ) {
            (None, None) => Ok(None),
            (Some(total), Some(scans)) if scans > 0 && scans < total && total <= 4096 => {
                Ok(Some(Self {
                    max_active_rpcs: total,
                    max_block_scans: scans,
                }))
            }
            _ => anyhow::bail!("Endpoint reported incomplete or invalid wallet concurrency limits"),
        }
    }
}

pub(super) fn test_private(address: &str) -> Result<Value> {
    let report = test(address)?;
    ensure!(!report["wallet_limits"].is_null(),
        "The running wallet service does not report concurrency protection. Update to a compatible Zovereign runtime with wallet limits before sharing it");
    Ok(report)
}

async fn get<I, O>(
    client: &mut Grpc<Channel>,
    rpc: &'static str,
    input: I,
) -> Result<tonic::Response<O>>
where
    I: Message + Default + 'static,
    O: Message + Default + 'static,
{
    client
        .ready()
        .await
        .context("Wallet gRPC channel unavailable")?;
    let response = client
        .unary(
            Request::new(input),
            PathAndQuery::from_static(rpc),
            ProstCodec::default(),
        )
        .await
        .with_context(|| format!("Wallet endpoint failed {rpc}"))?;
    Ok(response)
}

pub(super) fn test(address: &str) -> Result<Value> {
    let (endpoint, tls) = endpoint(address)?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    runtime.block_on(async {
        let channel = endpoint.connect().await.context("Could not establish a trusted HTTP/2 connection to the wallet endpoint")?;
        let mut client = Grpc::new(channel).max_decoding_message_size(16 * 1024 * 1024);
        let response: tonic::Response<LightdInfo> = get(&mut client, "/cash.z.wallet.sdk.rpc.CompactTxStreamer/GetLightdInfo", Empty {}).await?;
        let limits = WalletLimits::reported(response.metadata())?;
        let info = response.into_inner();
        ensure!(info.chain == "main", "The wallet endpoint is not serving Zcash mainnet");
        ensure!(info.height > 0 && info.estimated > 0 && info.estimated.saturating_sub(info.height) <= 5,
            "The wallet endpoint has not reached its estimated chain tip");
        let height = info.height.saturating_sub(1).max(1);
        let block: Block = get(&mut client, "/cash.z.wallet.sdk.rpc.CompactTxStreamer/GetBlock", BlockId {height}).await?.into_inner();
        ensure!(block.height == height && block.hash.len() == 32, "Endpoint returned an invalid compact block");
        Ok(json!({"ready":true, "endpoint":address, "tls_verified":tls, "chain":"main", "compact_block_height":height,
            "tested_from":"this device","wallet_limits":limits}))
    })
}

#[cfg(test)]
mod tests {
    use super::endpoint;
    #[test]
    fn plaintext_requires_numeric_loopback_and_no_credentials_or_path() {
        for good in ["http://127.0.0.1:19067", "http://[::1]:9067"] {
            assert!(endpoint(good).is_ok());
        }
        for bad in [
            "http://100.65.1.2:9067",
            "http://localhost:9067",
            "http://127.0.0.1/path",
            "http://a@127.0.0.1",
            "http://127.0.0.1/?tag=yes",
            "ftp://127.0.0.1",
        ] {
            assert!(endpoint(bad).is_err(), "{bad}");
        }
    }
}
