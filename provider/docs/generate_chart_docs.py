"""Generate synthetic, realistic supporting documents (PDF attachments) for the PA demo orders.

Every document is consistent with CLINICAL.CLINICAL_NOTE and QUESTIONNAIRE_RESPONSE (42_order_model.sql),
carries a SYNTHETIC banner, and lands at out/<MRN>/<file>.pdf -> uploaded to @CLINICAL.CHART_DOCS/<MRN>/
so the Document node (AI_PARSE_DOCUMENT) and the EHR order screen pick them up as attachments.

usage: python3 generate_chart_docs.py            # writes out/ and docs_manifest.csv
"""
import csv
import os

from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")

# Must match CLINICAL.PATIENT (generated in 10_data.sql) - checked 2026-10-27.
PATIENTS = {
    "LH-0048213": ("Maria Alvarez", "1979-12-26", "MER-00500100"),
    "LH-0048217": ("Elena Petrov", "1982-02-01", "MER-00500104"),
    "LH-0048221": ("Omar Larsen", "1983-01-05", "MER-00500108"),
    "LH-0048214": ("Kofi Brooks", "1955-06-21", "MER-00500101"),
    "LH-0048239": ("Aisha Rahman", "1982-08-10", "MER-00500126"),
}

ss = getSampleStyleSheet()
H = ParagraphStyle("h", parent=ss["Heading2"], fontSize=13, spaceAfter=4, textColor=colors.HexColor("#1b3a6b"))
S = ParagraphStyle("s", parent=ss["Heading4"], fontSize=10, spaceBefore=8, spaceAfter=2)
B = ParagraphStyle("b", parent=ss["BodyText"], fontSize=9.5, leading=13)
SM = ParagraphStyle("sm", parent=B, fontSize=8, textColor=colors.HexColor("#555555"))

# (mrn, order_id, file, doc_type, date, facility, author, title, sections[(heading, text)])
DOCS = [
    ("LH-0048213", "ORD-90001", "2026-09-02_office_visit_shah.pdf", "Progress note", "2026-09-02",
     "Lakeside Health Family Medicine", "Priya Shah, MD (NPI 1467583921)", "Office Visit - Low Back Pain Follow-up", [
        ("Chief complaint", "Low back pain with left leg radiation, now 11 weeks."),
        ("History", "Onset mid-June 2026 after gardening. Completed 4 weeks of supervised physical therapy "
                    "(8 sessions) and 6 weeks of naproxen 500 mg BID without meaningful relief. Continues daily "
                    "home exercise program. Pain 6/10. New numbness over dorsum of left foot for 10 days."),
        ("Examination", "Straight leg raise positive on the left at 40 degrees. Left EHL strength 4/5, "
                        "ankle dorsiflexion 5/5. Diminished sensation L5 dermatome left. Reflexes symmetric."),
        ("Red flags", "Reviewed and negative: no saddle anesthesia, no bowel or bladder change, no fever, "
                      "no weight loss, no history of malignancy, no trauma."),
        ("Assessment", "Lumbar radiculopathy, left L5 (M54.16), with new motor deficit after failed conservative therapy."),
        ("Plan", "MRI lumbar spine without contrast (CPT 72148). Refer to spine surgery for evaluation of "
                 "decompression vs epidural steroid injection pending MRI. Continue home exercise."),
    ]),
    ("LH-0048213", "ORD-90001", "2026-08-11_pt_discharge_summary.pdf", "PT discharge summary", "2026-08-11",
     "Northside Physical Therapy", "Daniel Reyes, PT, DPT", "Physical Therapy Discharge Summary", [
        ("Episode", "Referred 2026-07-14 for low back pain with radiation. 8 of 8 visits completed 2026-07-15 to 2026-08-11 (4 weeks)."),
        ("Interventions", "Core stabilization, McKenzie extension program, neural mobilization, patient education."),
        ("Outcome measures", "Oswestry Disability Index 42% at intake, 40% at discharge. NPRS 6/10 at intake and discharge."),
        ("Assessment", "Plateaued. Radicular symptoms unchanged. Goals not met."),
        ("Recommendation", "Return to referring provider for further evaluation. Continue home exercise program."),
    ]),
    ("LH-0048213", "ORD-90001", "2026-07-20_xray_lumbar_outside.pdf", "Imaging report", "2026-07-20",
     "Riverbend Imaging Center (outside record)", "Helen Marsh, MD - Radiology", "Radiograph Lumbar Spine, 2 views", [
        ("Indication", "Low back pain with left leg radiation."),
        ("Findings", "Mild disc space narrowing at L4-L5 and L5-S1. No fracture, spondylolisthesis or destructive lesion. "
                     "Alignment maintained."),
        ("Impression", "Mild degenerative disc disease L4-S1. Radiographs cannot assess neural compression; "
                       "MRI recommended if radicular symptoms persist."),
    ]),
    ("LH-0048213", "ORD-90001", "2026-09-02_medication_history.pdf", "Medication history", "2026-09-02",
     "Lakeside Health Pharmacy Services", "EHR medication reconciliation", "Medication History - Analgesic Trials", [
        ("Naproxen 500 mg PO BID", "Dispensed 2026-07-14 and 2026-08-12 (30-day fills). Duration 6 weeks. Reported partial relief only."),
        ("Cyclobenzaprine 5 mg PO QHS PRN", "Dispensed 2026-07-14, 14-day supply. Discontinued for sedation."),
        ("Acetaminophen 1 g PO TID PRN", "Over the counter, patient reported."),
    ]),
    ("LH-0048213", "ORD-90001", "2026-09-02_home_exercise_log.pdf", "Patient-reported log", "2026-09-02",
     "Lakeside Health Patient Portal", "Patient-entered, reviewed by P. Shah, MD", "Home Exercise Program Log", [
        ("Program", "McKenzie extension series and core stabilization, prescribed by Northside PT on 2026-08-11."),
        ("Adherence", "Logged daily 2026-08-12 through 2026-09-01 (21 of 21 days). Average session 20 minutes."),
        ("Symptoms", "Pain unchanged 5-6/10. New left foot numbness first logged 2026-08-23."),
    ]),
    ("LH-0048217", "ORD-95002", "2026-09-16_cardiology_consult_kim.pdf", "Consult note", "2026-09-16",
     "Lakeside Health Cardiology", "R. Kim, MD (NPI 1265019384)", "Cardiology Consultation", [
        ("Reason for consult", "New systolic murmur and exertional dyspnea."),
        ("History", "44-year-old with 3 months of progressive dyspnea climbing one flight of stairs. No syncope. "
                    "No prior echocardiogram on record."),
        ("Examination", "Grade 3/6 crescendo-decrescendo systolic murmur at right upper sternal border radiating to carotids. "
                        "Soft S2. No edema."),
        ("Assessment", "Suspected aortic stenosis, possible bicuspid aortic valve (R01.1), dyspnea on exertion (R06.09)."),
        ("Plan", "Complete transthoracic echocardiogram (CPT 93306). Follow up after results."),
    ]),
    ("LH-0048217", "ORD-95002", "2026-09-16_ecg_report.pdf", "Diagnostic report", "2026-09-16",
     "Lakeside Health Cardiology", "R. Kim, MD", "12-lead ECG", [
        ("Findings", "Sinus rhythm 74 bpm. Left ventricular hypertrophy by voltage criteria with repolarization abnormality."),
        ("Comparison", "None available."),
    ]),
    ("LH-0048221", "ORD-90003", "2026-09-22_urgent_care_note.pdf", "Urgent care note", "2026-09-22",
     "Lakeside Health Urgent Care", "Priya Shah, MD", "Urgent Care Visit - Acute Low Back Pain", [
        ("History", "Acute low back pain for 2 weeks after lifting furniture. No radiation. Conservative therapy not yet attempted."),
        ("Examination", "Paraspinal tenderness L4-L5. Neurologic exam normal. Straight leg raise negative."),
        ("Red flags", "None identified."),
        ("Plan", "Patient requests MRI. Advised NSAIDs, activity as tolerated and physical therapy referral."),
    ]),
]

# Held documents: staged in @CHART_DOCS but NOT in the manifest / DOCUMENT_ATTACHMENT, so the order starts without
# them. A coordinator attaches them from the chart (Supervised "Add from the chart", or Interactive); the demo persona
# does the same. Consistent with CLINICAL_NOTE N-0005 / N-0105.
HELD = [
    ("LH-0048214", "ORD-90002", "2026-09-03_surgical_pathology.pdf", "Pathology report", "2026-09-03",
     "Riverbend Pathology Associates (outside lab)", "Anita Desai, MD - Anatomic Pathology", "Surgical Pathology Report - Lung Biopsy", [
        ("Specimen", "Right upper lobe lung, CT-guided core needle biopsy, 3 cores."),
        ("Diagnosis", "Non-small cell lung carcinoma, adenocarcinoma, moderately differentiated."),
        ("Stage", "Clinical stage IIIB (cT3 N2 M0); unresectable per tumor board 2026-09-08, not a candidate for definitive chemoradiation."),
        ("Molecular", "EGFR mutation not detected. ALK rearrangement not detected (IHC D5F3)."),
    ]),
    ("LH-0048214", "ORD-90002", "2026-09-05_pdl1_22c3_report.pdf", "Biomarker report", "2026-09-05",
     "Riverbend Pathology Associates (outside lab)", "Anita Desai, MD - Anatomic Pathology", "PD-L1 IHC 22C3 pharmDx Report", [
        ("Specimen", "Right upper lobe lung core biopsy (same block as surgical pathology report)."),
        ("Result", "PD-L1 tumor proportion score (TPS): 65 percent."),
        ("Interpretation", "High PD-L1 expression (TPS at least 50 percent)."),
    ]),
    # In the chart but never attached up front: the payer's ONC-19 policy text asks for ECOG 0-2, which the
    # questionnaire doesn't carry. The coordinator attaches it from the chart when the payer requests it.
    ("LH-0048214", "ORD-90002", "2026-09-10_oncology_consult_ecog.pdf", "Consult note", "2026-09-10",
     "Lakeside Health Oncology", "M. Okonkwo, MD - Medical Oncology", "Oncology Consultation - Performance Status", [
        ("History", "Newly diagnosed non-small cell lung carcinoma, adenocarcinoma, clinical stage IIIB (cT3 N2 M0); "
                    "unresectable per tumor board 2026-09-08 and not a candidate for definitive chemoradiation."),
        ("Performance status", "ECOG performance status 1: symptomatic but completely ambulatory; restricted in "
                               "physically strenuous activity, able to carry out light work. Assessed at this visit."),
        ("Biomarkers", "PD-L1 IHC 22C3 tumor proportion score 65 percent (2026-09-05). EGFR mutation not detected; "
                       "ALK rearrangement not detected."),
        ("Assessment and plan", "Eligible for first-line single-agent pembrolizumab 200 mg IV every 3 weeks. "
                                "Prior authorization requested; baseline labs and thyroid function ordered."),
    ]),
    # Grey-zone echo (ORD-95105): N-0105 defers the symptom review to this intake, which is in the chart but not on
    # the order. The Automated lane stalls on C1; in Supervised review the coordinator attaches it against C1.
    ("LH-0048239", "ORD-95105", "2026-10-09_preop_nursing_intake_cardiac_symptoms.pdf", "Nursing intake", "2026-10-09",
     "Lakeside Health Pre-operative Clinic", "J. Alvarez, RN - reviewed by R. Kim, MD", "Pre-operative Nursing Intake", [
        ("Reason for visit", "Pre-operative assessment before elective inguinal hernia repair."),
        ("Cardiopulmonary review", "New exertional dyspnea climbing one flight of stairs over the past 2 months (NYHA class II). "
                                   "Evening ankle swelling. No chest pain, no syncope."),
        ("Exam", "Bilateral 1+ pitting ankle edema. Grade 2/6 systolic murmur at the left sternal border, louder than the "
                 "2019 description."),
        ("Assessment", "Symptoms suggestive of heart failure and suspected valvular heart disease (Dr. R. Kim). "
                       "Transthoracic echocardiogram indicated before elective surgery."),
    ]),
]


def _header(mrn, doc):
    name, dob, member = PATIENTS[mrn]
    t = Table([[f"Patient: {name}", f"MRN: {mrn}", f"DOB: {dob}"],
               [f"Member ID: {member}", f"Date of service: {doc[4]}", f"Document: {doc[3]}"]],
              colWidths=[2.4 * inch, 2.1 * inch, 2.4 * inch])
    t.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8.5), ("BOX", (0, 0), (-1, -1), 0.5, colors.grey),
                           ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f2f6fc"))]))
    return t


def build(doc):
    mrn, _, fname, _, _, facility, author, title, sections = doc
    path = os.path.join(OUT, mrn, fname)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    story = [Paragraph(facility, SM), Paragraph(title, H), _header(mrn, doc), Spacer(1, 6)]
    for heading, text in sections:
        story += [Paragraph(heading, S), Paragraph(text, B)]
    story += [Spacer(1, 14), Paragraph(f"Electronically signed: {author}", B),
              Spacer(1, 18), Paragraph("SYNTHETIC RECORD - generated for demonstration. Contains no real patient data.", SM)]
    SimpleDocTemplate(path, pagesize=LETTER, leftMargin=0.8 * inch, rightMargin=0.8 * inch,
                      topMargin=0.7 * inch, bottomMargin=0.7 * inch, title=title, author=author).build(story)
    return path


def main():
    rows = []
    for d in DOCS:
        build(d)
        rows.append({"ORDER_ID": d[1], "MRN": d[0], "RELATIVE_PATH": f"{d[0]}/{d[2]}", "DOC_TYPE": d[3],
                     "DOC_DATE": d[4], "SOURCE": d[5], "AUTHOR": d[6], "TITLE": d[7]})
    with open(os.path.join(HERE, "docs_manifest.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} documents -> {OUT}")
    for d in HELD:
        build(d)
    print(f"{len(HELD)} held documents -> {OUT} (not in manifest)")


if __name__ == "__main__":
    main()
