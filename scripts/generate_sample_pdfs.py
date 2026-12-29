"""Generate sample GST Sales and Purchase Invoice PDFs for testing."""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.patches as patches
import matplotlib.pyplot as plt

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "data" / "samples"


def make_invoice_pdf(out_path: Path, data: dict) -> None:
    fig = plt.figure(figsize=(8.27, 11.69))  # A4
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 140)
    ax.axis("off")

    # Outer border
    ax.add_patch(patches.Rectangle((5, 8), 90, 124, fill=False, edgecolor="#222222", linewidth=1.5))

    # Header bar
    ax.add_patch(patches.Rectangle((5, 118), 90, 14, facecolor="#1F3A5F", edgecolor="#222222", linewidth=1.0))
    ax.text(50, 126.5, data["title"], ha="center", va="center", fontsize=17, fontweight="bold", color="white")
    ax.text(50, 121.2, data["subtitle"], ha="center", va="center", fontsize=9, color="#DCE6F2")

    # Seller & Invoice Meta boxes
    ax.add_patch(patches.Rectangle((5, 96), 52, 22, fill=False, edgecolor="#444444", linewidth=0.8))
    ax.add_patch(patches.Rectangle((57, 96), 38, 22, fill=False, edgecolor="#444444", linewidth=0.8))

    ax.text(7.5, 114, "SELLER / SUPPLIER", fontsize=7.5, fontweight="bold", color="#555555")
    ax.text(7.5, 109.5, data["seller_name"], fontsize=11, fontweight="bold", color="#111111")
    ax.text(7.5, 105.5, data["seller_addr"], fontsize=8.5, color="#333333")
    ax.text(7.5, 101.5, f"GSTIN: {data['seller_gstin']}", fontsize=8.5, fontweight="bold", color="#111111")
    ax.text(7.5, 98.0, f"State: {data['seller_state']}", fontsize=8.5, color="#333333")

    ax.text(59.5, 114, "INVOICE DETAILS", fontsize=7.5, fontweight="bold", color="#555555")
    ax.text(59.5, 109.5, f"Invoice No:   {data['invoice_no']}", fontsize=9, fontweight="bold", color="#111111")
    ax.text(59.5, 105.5, f"Invoice Date: {data['invoice_date']}", fontsize=9, color="#111111")
    ax.text(59.5, 101.5, f"Ref No:       {data['ref_no']}", fontsize=9, color="#333333")
    ax.text(59.5, 98.0, f"Supply Type:  {data['supply_type']}", fontsize=8.3, color="#333333")

    # Buyer box
    ax.add_patch(patches.Rectangle((5, 79), 90, 17, fill=False, edgecolor="#444444", linewidth=0.8))
    ax.text(7.5, 92.5, "BILL TO / BUYER", fontsize=7.5, fontweight="bold", color="#555555")
    ax.text(7.5, 88.2, data["buyer_name"], fontsize=11, fontweight="bold", color="#111111")
    ax.text(7.5, 84.3, data["buyer_addr"], fontsize=8.5, color="#333333")
    ax.text(
        7.5,
        80.8,
        f"GSTIN: {data['buyer_gstin']}    |    State: {data['buyer_state']}",
        fontsize=8.5,
        color="#111111",
    )

    # Line items table header
    ax.add_patch(patches.Rectangle((5, 68), 90, 7, facecolor="#E9EEF5", edgecolor="#444444", linewidth=0.8))
    cols = [(7, "Sr."), (13, "Description"), (51, "HSN/SAC"), (63, "Qty"), (72, "Rate (INR)"), (83, "Amount (INR)")]
    for x, label in cols:
        ax.text(x, 71.5, label, fontsize=8, fontweight="bold", va="center", color="#111111")

    # Line item rows
    y = 63
    for idx, item in enumerate(data["items"], start=1):
        ax.add_patch(patches.Rectangle((5, y - 4), 90, 9, fill=False, edgecolor="#AAAAAA", linewidth=0.5))
        ax.text(7, y + 0.5, str(idx), fontsize=8.5, va="center")
        ax.text(13, y + 0.5, item[0], fontsize=8.5, va="center")
        ax.text(51, y + 0.5, item[1], fontsize=8.5, va="center")
        ax.text(63, y + 0.5, str(item[2]), fontsize=8.5, va="center")
        ax.text(72, y + 0.5, f"{item[3]:,.2f}", fontsize=8.5, va="center")
        ax.text(83, y + 0.5, f"{item[4]:,.2f}", fontsize=8.5, va="center", fontweight="bold")
        y -= 9

    # Totals box
    ty = 47
    ax.add_patch(patches.Rectangle((55, ty - 22), 40, 26, fill=False, edgecolor="#444444", linewidth=0.9))
    for label, val, bold in data["totals"]:
        weight = "bold" if bold else "normal"
        size = 10 if bold else 8.8
        color = "#1F3A5F" if bold else "#222222"
        ax.text(57.5, ty, label, fontsize=size, fontweight=weight, color=color, va="center")
        ax.text(92.5, ty, f"INR {val:,.2f}", fontsize=size, fontweight=weight, color=color, ha="right", va="center")
        ty -= 5.2

    # Amount in words & Bill ref
    ax.add_patch(patches.Rectangle((5, 25), 50, 26, fill=False, edgecolor="#444444", linewidth=0.8))
    ax.text(7.5, 47, "AMOUNT IN WORDS", fontsize=7.5, fontweight="bold", color="#555555")
    ax.text(7.5, 42, data["amount_words"], fontsize=9, fontweight="bold", color="#111111")
    ax.text(7.5, 34, "PAYMENT / BILL REFERENCE", fontsize=7.5, fontweight="bold", color="#555555")
    ax.text(7.5, 29.5, f"Bill Type: New Ref   |   Bill Name: {data['invoice_no']}", fontsize=8.5, color="#222222")

    # Footer
    ax.text(
        7.5,
        19,
        "Declaration: This is a computer-generated sample GST Tax Invoice for testing TallyPrime Auto-Poster.",
        fontsize=7.8,
        color="#555555",
    )
    ax.text(7.5, 14.5, f"Narration: {data['narration']}", fontsize=8.2, color="#333333")
    ax.text(
        92.5,
        11.5,
        f"For {data['seller_name']}   (Authorised Signatory)",
        ha="right",
        fontsize=8.2,
        fontweight="bold",
        color="#222222",
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, format="pdf")
    plt.close(fig)


def main() -> None:
    sales_data = {
        "title": "TAX INVOICE (SALES)",
        "subtitle": "Original for Recipient  |  Sample Document for Testing",
        "seller_name": "Test Company",
        "seller_addr": "101 Business Park, Pune, Maharashtra - 411001",
        "seller_gstin": "27AABCT1234F1Z5",
        "seller_state": "Maharashtra (27)",
        "invoice_no": "INV-2026-001",
        "invoice_date": "2026-04-01",
        "ref_no": "S001",
        "supply_type": "Intra-State (CGST + SGST)",
        "buyer_name": "Apex Traders",
        "buyer_addr": "45 Market Road, Mumbai, Maharashtra - 400001",
        "buyer_gstin": "27AABCA5678K1Z2",
        "buyer_state": "Maharashtra (27)",
        "items": [
            ("IT Consulting & Automation Services", "998314", 1, 10000.00, 10000.00),
        ],
        "totals": [
            ("Taxable Value", 10000.00, False),
            ("Output CGST @ 9%", 900.00, False),
            ("Output SGST @ 9%", 900.00, False),
            ("Grand Total", 11800.00, True),
        ],
        "amount_words": "INR Eleven Thousand Eight Hundred Only",
        "narration": "Intra-state sale of services",
    }

    purchase_data = {
        "title": "TAX INVOICE (PURCHASE BILL)",
        "subtitle": "Sample Vendor Invoice for Testing",
        "seller_name": "Cloud Infra Pvt Ltd",
        "seller_addr": "88 Tech Tower, Bengaluru, Karnataka - 560001",
        "seller_gstin": "29AABCC9012M1Z9",
        "seller_state": "Karnataka (29)",
        "invoice_no": "BILL-882",
        "invoice_date": "2026-04-02",
        "ref_no": "P002",
        "supply_type": "Inter-State (IGST)",
        "buyer_name": "Test Company",
        "buyer_addr": "101 Business Park, Pune, Maharashtra - 411001",
        "buyer_gstin": "27AABCT1234F1Z5",
        "buyer_state": "Maharashtra (27)",
        "items": [
            ("Managed Cloud Hosting - April 2026", "998315", 1, 12000.00, 12000.00),
        ],
        "totals": [
            ("Taxable Value", 12000.00, False),
            ("Input IGST @ 5%", 600.00, False),
            ("Round Off", 0.00, False),
            ("Grand Total", 12600.00, True),
        ],
        "amount_words": "INR Twelve Thousand Six Hundred Only",
        "narration": "Inter-state hosting invoice",
    }

    sales_pdf = SAMPLES_DIR / "sample_sales_invoice.pdf"
    purchase_pdf = SAMPLES_DIR / "sample_purchase_invoice.pdf"
    make_invoice_pdf(sales_pdf, sales_data)
    make_invoice_pdf(purchase_pdf, purchase_data)
    print(f"Created: {sales_pdf}")
    print(f"Created: {purchase_pdf}")


if __name__ == "__main__":
    main()
