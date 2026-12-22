# Session-reviewed PDF

The reviewed export contains the four current SOAP sections and exactly the ICD-10 codes and catalog descriptions confirmed by the reviewer. It records the active audio identifier and report creation time in UTC. It is an AI-assisted draft with no authenticated clinical signature. Review state lives in the current Streamlit session. Preparing the PDF makes no API request and writes no review data to a database.

The **Original AI-Generated PDF** is a separate backend report. It uses the stored AI-generated note and performs its own ICD catalog lookup. It excludes session reviewer edits and selections.

## Prepare and inspect a report

1. Use a synthetic consultation. Upload audio, generate the transcript and SOAP, and generate ICD suggestions.
2. Edit the SOAP draft as needed and choose **Mark SOAP as Reviewed**. If Assessment changed, **Refresh suggestions** sends that text to the local API for a new lookup. Success clears all prior selections and confirmation. You can also clear the selection and explicitly confirm no codes.
3. Select the intended ICD codes and choose **Confirm ICD Selection**. Confirm with zero codes when appropriate.
4. In **Clinical report**, choose **Prepare Session-Reviewed PDF**, then **Download Session-Reviewed PDF**.
5. Open the file in a PDF viewer. Check the audio identifier, UTC creation time, all four SOAP sections, the selected codes and descriptions, and the draft footer. Use a long note to inspect page breaks. With no codes selected, look for **No ICD-10 codes selected during review.**
6. Change a SOAP section or ICD selection and check that the reviewed download disappears. Reconfirm any affected review and prepare the PDF again.

For a text comparison, run `pdftotext -layout session-reviewed-AUDIO_ID.pdf -` if Poppler is installed. PDF line wrapping can add visual line breaks. Files already downloaded remain on the recipient’s device.

## Fonts

ReportLab embeds glyphs from available local Noto Sans, DejaVu Sans, Noto Sans Symbols 2, and bundled Bitstream Vera fonts. Coverage varies by machine. The renderer supports simple left-to-right layout. It stops with an export error for unsupported glyphs, combining marks, right-to-left text, and control characters such as tabs. For supported text, the renderer writes literal characters and adds line breaks for page layout.
