# Data provenance

## ICD-10-CM

The historical CSV matched the official **FY 2018 US ICD-10-CM** release for all 71,704 codes and their short and long descriptions. This historical vocabulary is used for reproducibility. The comparison used CMS’s 2018 Code Descriptions in Tabular Order archive, specifically `icd10cm_codes_2018.txt` and `icd10cm_order_2018.txt`. The Git import gives no source URL, author or terms for the exact six-column packaging. This snapshot excludes that CSV. [CMS archive](https://www.cms.gov/medicare/coding-billing/icd-10-codes/icd-10-cm-icd-10-pcs-gem-archive)

CDC/NCHS describes the US clinical modification as public domain in the United States. Credit CDC/NCHS and CMS when using the official files, avoid implying endorsement, and verify archive-specific and jurisdiction-specific terms before further distribution. WHO’s underlying international ICD-10 has separate copyright and licensing. The distinction matters when sourcing files. [NCHS committee transcript](https://ncvhs.hhs.gov/transcripts-minutes/transcript-of-the-june-21-2017-ncvhs-full-committee-meeting/) · [CDC use terms](https://www.cdc.gov/other/agencymaterials.html) · [WHO ICD-10 licensing](https://cdn.who.int/media/docs/default-source/publishing-policies/copyright/who-faq-licensing-icd-10.pdf)

## Supply a local catalog

Download a US ICD-10-CM release from the [CDC files page](https://www.cdc.gov/nchs/icd/icd-10-cm/files.html) or the [CMS archive](https://www.cms.gov/medicare/coding-billing/icd-10-codes/icd-10-cm-icd-10-pcs-gem-archive). Use FY2018 to reproduce the prior prototype’s catalog matching. Keep the ZIP, derived CSV and their provenance records outside Git and the Docker build context.

Choose [2018 Code Descriptions in Tabular Order](https://www.cms.gov/medicare/coding/icd10/downloads/2018-icd-10-code-descriptions.zip) under ICD-10-CM. Run this example from the repository root, substituting the absolute path to the downloaded ZIP. It writes a new UTF-8 CSV. It takes the official short and long titles verbatim and fills the unused category fields with the code and long title for each row.

```sh
mkdir -p app/data
python - /absolute/path/to/2018-icd-10-code-descriptions.zip app/data/icd10.csv <<'PY'
import csv
import sys
import zipfile

archive_path, output_path = sys.argv[1:]
with zipfile.ZipFile(archive_path) as archive:
    lines = archive.read("icd10cm_order_2018.txt").decode("utf-8-sig").splitlines()
with open(output_path, "x", newline="", encoding="utf-8") as output:
    writer = csv.writer(output)
    for line in lines:
        if line[14:15] == "1":
            code = line[6:13].strip()
            short = line[16:76].strip()
            long = line[77:].strip()
            writer.writerow([code, "", code, short, long, long])
PY
```

You may supply a CSV you are authorized to use in the same headerless format. The six columns are category, code suffix, code, short description, long description, and category description. Lookup uses the code and short description. Restart the API after changing a loaded catalog. See the [read-only Docker mount](development-setup.md#docker-compose-v1) for container use.

For local Python, the application reads `app/data/icd10.csv`. For Compose, set `ACS_ICD_CATALOG_FILE` in the private `.env.compose` file to the absolute host path of this CSV. Use both `compose.yaml` and `compose.icd.yaml`. The mount points to `/srv/scribe/app/data/icd10.csv` and disallows creation of a missing host path. Do not commit the catalog. With no catalog the real ICD and original report endpoints respond with HTTP 503.

## Demo assets

The synthetic V1 runner generates a silent WAV. Authored fixtures supply the transcript, SOAP and code responses. The ten examples in `evaluation/synthetic.json` use simulated outputs. Redistribution of these authored fixtures and four fictional workflow screenshots has been approved by the repository owner. See [source provenance](../NOTICE.md).

Earlier public history contains eight MP3 recordings and their transcripts. Their names, lengths and ZIP CRC-32 values matched the [Collection of simulated medical exams](https://doi.org/10.6084/m9.figshare.16550013.v1) by Christopher William Smith, Faiha Fareez and collaborators. Figshare lists the dataset under CC0. See the [study describing the simulated interviews](https://www.nature.com/articles/s41597-022-01423-1). These files are excluded from this candidate tree. No recording from that collection is needed for the synthetic demo.

The historical report and diagnostic logs are also excluded. A targeted historical review found substantial eight-word phrase overlap between the report and the known simulated CAR0002 reference transcript. Full report provenance remains unconfirmed. No credential or direct patient identifier patterns were found in the historical report text or the 16 historical log blobs reviewed. Keep runtime recordings, uploaded filenames, transcripts, rendered documents and diagnostic logs private.
