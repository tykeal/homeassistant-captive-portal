<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Offline new-password blocklist

From the [2021-12-20 Have I Been Pwned Pwned Passwords v8 release][release],
SHA-1 ordered by count. The publisher archive is available as
[`pwned-passwords-sha1-ordered-by-count-v8.7z`][archive].
It contains no account identities. The [publisher's terms][terms] apply.

Read all entries down to and including the entire equal-frequency group
containing the 100,000th entry (count 3,035; 100,018 entries considered).
Order by descending count, then by ascending digest bytes; take the first
100,000 entries. Sort the selected binary digests in ascending byte order
for lookup and concatenate without headers or separators.

- Entries: 100,000; exactly 2,000,000 bytes.
- SHA-256: `e14325238cff4031309ead5189318e3ee3c4065d8b292366dc0ad5faeb4a7fd7`.

The snapshot is not exhaustive. Only local whole-value membership tests
use SHA-1; stored credentials use Argon2id. No plaintext corpus or network
lookup is used. Update the corpus, digest and documentation together.

[release]: https://www.troyhunt.com/open-source-pwned-passwords-with-fbi-feed-and-225m-new-nca-passwords-is-now-live/
[archive]: https://archive.org/download/pwned-passwords-version-8/pwned-passwords-sha1-ordered-by-count-v8.7z
[terms]: https://haveibeenpwned.com/TermsOfUse
