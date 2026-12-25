//! SHA-256 helpers delegating to `pm_barrier_ledger` (`sha2` workspace crate)
//! with the repository's CRLF→LF normalisation rule.

pub use pm_barrier_ledger::{hex_encode, normalize_crlf, sha256_bytes, sha256_hex};

/// Streaming SHA-256 state delegating to `pm_barrier_ledger::Sha256Hasher`.
#[derive(Clone, Debug, Default)]
pub struct Sha256(pm_barrier_ledger::Sha256Hasher);

impl Sha256 {
    pub fn new() -> Self {
        Self(pm_barrier_ledger::Sha256Hasher::new())
    }

    pub fn update(&mut self, data: &[u8]) {
        self.0.update(data);
    }

    pub fn finalize(self) -> [u8; 32] {
        self.0.finalize()
    }
}

pub fn sha256_normalized_hex(data: &[u8]) -> String {
    pm_barrier_ledger::normalized_sha256_hex(data)
}

/// True iff `value` is exactly 64 lowercase hexadecimal characters.
pub fn is_sha256_hex(value: &str) -> bool {
    pm_barrier_ledger::is_lowercase_sha256(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn known_sha256_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        let mut chunked = Sha256::new();
        chunked.update(b"ab");
        chunked.update(b"c");
        assert_eq!(hex_encode(&chunked.finalize()), sha256_hex(b"abc"));
    }

    #[test]
    fn crlf_normalisation_is_uniform() {
        assert_eq!(normalize_crlf(b"a\r\nb\r\n"), b"a\nb\n");
        assert_eq!(
            sha256_normalized_hex(b"a\r\nb\r\n"),
            sha256_normalized_hex(b"a\nb\n")
        );
        assert_ne!(sha256_hex(b"a\r\nb"), sha256_hex(b"a\nb"));
    }

    #[test]
    fn hex_validation_is_strict_lowercase() {
        assert!(is_sha256_hex(&"a".repeat(64)));
        assert!(!is_sha256_hex(&"A".repeat(64)));
        assert!(!is_sha256_hex(&"a".repeat(63)));
    }
}
