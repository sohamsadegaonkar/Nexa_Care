# Azure-only synthetic catalog signing candidate

This adapter is an offline candidate on top of the accepted staging config
overlay. It does **not** select a live provider, change either startup gate,
replace the AWS factory, or change a patient-device consent verifier.

- Require explicitly opted-in synthetic Azure-only staging and the exact version
  of a dedicated catalog P-256 key, separate from patient DEK wrapping.
- The normal verifier uses only a scoped public-key metadata reader and receives
  no signing client. Only an independently authorized catalog publisher may
  receive a client scoped to sign with that version. Use managed identities;
  do not supply private material, user credentials, or a local signer.
- Require an exact enabled, currently valid key and a public-only
  P-256 point. Azure receives only the existing SHA-256 digest. Convert the
  returned ES256 R||S signature to the existing ASN.1 DER artifact encoding,
  then independently verify it with the pinned key and a prehashed SHA-256
  verification operation. Treat readiness metadata and verification of a
  particular signed artifact as different evidence.
- References: [Azure Key Vault ES256 and key operations](https://learn.microsoft.com/en-us/azure/key-vault/keys/about-keys-details),
  [Azure Sign REST contract](https://learn.microsoft.com/en-us/rest/api/keyvault/keys/sign/sign?view=rest-keyvault-keys-2025-07-01),
  [RFC 7518 section 3.4](https://www.rfc-editor.org/rfc/rfc7518#section-3.4).

## Gates this patch deliberately does not clear

1. Confirm the approved synthetic key version, its operations, distinct
   reader/publisher identities and private reachability. Azure request evidence
   must be real and value-free. SDK-model and simulated-client tests are not it.
2. Use an approved synthetic catalog artifact to exercise the existing pinned
   manifest/key/version verification through its real application boundary.
   Do not reuse an AWS-signed artifact under a different key identifier.
3. Separately implement and review a complete, explicitly selected Azure-only
   composition/preflight and readiness path. The canonical production-like
   preflight still requires S3/KMS/AWS; Blob, wrapping, OCR, catalog, scanner,
   DB and Redis must each qualify before changing that gate. Preserve legacy
   AWS/hybrid behavior and do not bypass either guard to open a URL.
4. No staging activation, release, patient data, access expansion, legal claim,
   governance change, or migration is authorized by this runbook.
