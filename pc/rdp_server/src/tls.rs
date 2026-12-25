use std::sync::Arc;

use anyhow::{Context, Result};
use rcgen::{CertificateParams, DistinguishedName, DnType, KeyPair};
use tokio_rustls::rustls::ServerConfig;
use tokio_rustls::rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use tokio_rustls::TlsAcceptor;

/// Generates an ephemeral self-signed TLS certificate in memory and builds a
/// `tokio_rustls::TlsAcceptor` backed by the `ring` crypto provider.
pub fn build_self_signed_tls_acceptor() -> Result<TlsAcceptor> {
    let mut params = CertificateParams::new(vec![
        "localhost".to_owned(),
        "screenconnect".to_owned(),
        "127.0.0.1".to_owned(),
    ])
    .context("creating TLS certificate parameters")?;

    let mut dn = DistinguishedName::new();
    dn.push(DnType::CommonName, "ScreenConnect RDP Server");
    dn.push(DnType::OrganizationName, "ScreenConnect");
    params.distinguished_name = dn;

    let key_pair = KeyPair::generate().context("generating TLS key pair")?;
    let cert = params
        .self_signed(&key_pair)
        .context("signing self-signed TLS certificate")?;

    let cert_der = CertificateDer::from(cert.der().to_vec());
    let key_der = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key_pair.serialize_der()));

    #[allow(deprecated)]
    let provider = Arc::new(tokio_rustls::rustls::crypto::ring::default_provider());
    let server_config = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .context("configuring TLS protocol versions")?
        .with_no_client_auth()
        .with_single_cert(vec![cert_der], key_der)
        .context("configuring TLS server certificate")?;

    Ok(TlsAcceptor::from(Arc::new(server_config)))
}
