Subject: Re: Ticket #5823 - nightly batch errors and charges

Hello,

Thank you for the clear report, and sorry for the disruption. You were right to question the charges.

Our servers were not down. Two separate things went wrong:

1. From early Friday, lookups for LLP entities failed on our side and we charged every attempt. Your retries multiplied it, which is how 18 businesses became 44 charges. Some unservable lookups were charged too.
2. For about ten minutes around 02:00 on both nights, our registry data connection was unavailable. Those calls were not charged. We are checking if it repeats.

What we did: LLP lookups work again, you are charged only for answers you receive, and a retry with the same X-Submission-Id returns the earlier result at no cost. We are crediting INR 240 for the 40 incorrect charges.

What to change on your side:
- Keep sending the same X-Submission-Id on every retry.
- Wait longer between retries (for example 2, 5, then 15 seconds).
- Do not retry 400 or 409 responses.

Tonight's batch is safe to run. If a check fails, resend it later with the same ID.

Kind regards,
Support Engineering
