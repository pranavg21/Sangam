# Practice a second settlement

These exact CSV files are fictional. They exercise the standard import path. The worked example is separate from ADV-2048. Use a fresh demo and the **Prism Health** payer at **Lotus Hospital**. Work as Meera Shah for entry or switch to Riya for advice and Kabir for banking. Source dates are in October 2026. The application rejects a future date.

## 1. Enter the payer advice

In Settlements, open the new settlement form and choose CSV. Attach [advice.csv](advice.csv). Use these independent controls.

| Input | Entry |
|---|---|
| Advice reference | ADV-81624 |
| Source | DOC-81624 |
| Payer decision | 1 October 2026 |
| Received | 2 October 2026 |
| Line count | 2 |
| Gross allowed | 38000 |
| Net | 36000 |

Review the preview against the source controls. Confirm only after checking. A second import with the same advice reference must fail.

## 2. Enter the bank evidence

Use the CSV path in Bank and attach [bank.csv](bank.csv). Choose the same payer, source **BNK-81624**, two entries and a total of **36000**. Confirm the preview. From the bank list, select all dates or a custom period including 2 October 2026. Search for the exact transaction token if needed.

## 3. Allocate the two deposits

| Transfer | Advice line | Amount | Evidence token |
|---|---|---:|---|
| TX-816241 | L-01 on ADV-81624 | 17000 | MAP-111 |
| TX-816242 | L-01 on ADV-81624 | 3000 | MAP-112 |
| TX-816242 | L-02 on ADV-81624 | 16000 | MAP-113 |

For this exercise only, assume the payer supplied the split above. Amounts or matching references alone would be insufficient. Open the transaction again for each split and check what remains.

## 4. Verify and hand over

Use Reports → coverage to verify **2 October through 2 October 2026**. Choose Prism Health and token **CTL-81624**. In a clean demo with no other entries that day, each source has two rows and a net of 36000. If other practice entries exist, review the complete source period first.

The allowance difference is ₹2,000 on CLM-816241. Withholding is another ₹2,000 and requires its own tax evidence. Cash outstanding and unapplied cash for these rows should each be zero. No recovered amount is established. Assign follow-ups, check the agreement and close with exceptions under independent review. For controller training, deliberately attempt the requester's own approval and confirm it is blocked.

The automated test in tests/test_examples.py parses these two files, verifies the controls, posts all three allocations and confirms the two remaining issues.
