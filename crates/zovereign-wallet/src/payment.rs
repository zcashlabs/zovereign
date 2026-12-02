use crate::bridge::{exchange, Answer, Request};
use crate::{read_backup, Wallet};
use anyhow::{ensure, Context, Result};
use serde::Serialize;
use serde_json::Value;

/// Operation to perform with the original payment journal entry.
#[derive(Debug, Clone, Copy, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Recovery {
    /// Read stored and observed transaction state without submitting.
    Inspect,
    /// Submit the exact retained transaction bytes after observation and approval.
    Retry,
    /// Release the input locks of an unbuilt proposal after approval.
    Abandon,
}

/// A wallet payment intent or recovery request. Monetary values are decimal strings in ZEC.
#[derive(Serialize)]
#[serde(
    tag = "kind",
    rename_all = "lowercase",
    rename_all_fields = "camelCase"
)]
pub enum Payment<'a> {
    /// Send to one address or one supported ZIP 321 payment URI.
    Send {
        /// Zcash address or URI.
        recipient: &'a str,
        /// Decimal amount for a plain address.
        #[serde(skip_serializing_if = "Option::is_none")]
        amount: Option<&'a str>,
        /// Optional private memo entered at the terminal.
        #[serde(skip_serializing_if = "Option::is_none")]
        memo: Option<&'a str>,
        /// Stable application request identifier.
        #[serde(skip_serializing_if = "Option::is_none")]
        request_id: Option<&'a str>,
    },
    /// Move the wallet's eligible owned transparent funds to its shielded pool.
    Shield {
        /// Stable application request identifier.
        #[serde(skip_serializing_if = "Option::is_none")]
        request_id: Option<&'a str>,
    },
    /// Inspect an operation, or explicitly recover retained work.
    Resume {
        /// Operation ID or transaction ID. Omit to list operations recorded in this wallet.
        #[serde(skip_serializing_if = "Option::is_none")]
        operation_id: Option<&'a str>,
        /// Requested action on the journal entry.
        mode: Recovery,
    },
}
impl std::fmt::Debug for Payment<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::Send { .. } => "Send(redacted)",
            Self::Shield { .. } => "Shield",
            Self::Resume { .. } => "Resume",
        })
    }
}

#[derive(Serialize)]
struct PaymentRequest<'a> {
    #[serde(flatten)]
    request: Request<'a>,
    payment: Payment<'a>,
}

impl Wallet {
    /// Review and execute one payment action while holding the exclusive wallet lock.
    /// The callback sees the SDK proposal or previously recorded exact transaction identities.
    ///
    /// # Errors
    /// Returns unlock, signing, network or journal errors. An unknown submission can be
    /// inspected with `wallet resume` without constructing another payment.
    pub fn payment(
        &self,
        payment: Payment<'_>,
        password: &str,
        approve: &mut dyn FnMut(&Value) -> Result<bool>,
    ) -> Result<Value> {
        let backup = self.root.join("profile/recovery.age");
        let expected = match &payment {
            Payment::Send { .. } => Some("send"),
            Payment::Shield { .. } => Some("shield"),
            Payment::Resume {
                mode: Recovery::Abandon,
                ..
            } => Some("abandon"),
            Payment::Resume {
                mode: Recovery::Retry,
                ..
            } => Some("retry"),
            Payment::Resume {
                mode: Recovery::Inspect,
                ..
            } => None,
        };
        let requires_signer = matches!(payment, Payment::Send { .. } | Payment::Shield { .. });
        ensure!(
            !requires_signer || backup.is_file(),
            "Spending requires a phrase-backed wallet; this profile has no signing backup"
        );
        let unlocked = self.unlock(password, &mut |_| {})?;
        let request = PaymentRequest {
            request: unlocked.request("payment"),
            payment,
        };
        let mut review_payment = |review: &Value| {
            ensure!(
                expected.is_some() && review["action"].as_str() == expected,
                "Unexpected wallet approval request"
            );
            let approved = approve(review)?;
            let secret = if approved && requires_signer {
                Some(read_backup(&backup, password)?)
            } else {
                None
            };
            Ok(Answer { approved, secret })
        };
        exchange(
            &unlocked.bundle,
            &request,
            &mut |_| {},
            Some(&mut review_payment),
        )
        .context("Wallet payment operation failed. Inspect the journal with 'zovereign wallet resume' before starting another payment")
    }
}
