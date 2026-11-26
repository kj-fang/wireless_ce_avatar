---
name: bluetooth-page-scan-analysis
description: Analyze BR/EDR page scan configuration, discoverability, connectability and incoming reconnect readiness.
metadata:
  avatar-domain: bt
  avatar-display-name: Bluetooth_Page_Scan_Analysis
  avatar-legacy-id: Bluetooth_Page_Scan_Analysis
---

0. Abort Condition
If Bluetooth_Connection_Lifecycle_Analysis is present in the current analysis session, stop immediately.
Return no findings, no conclusions, no recommendations and no root-cause assessment.
1. Report BR/EDR Page Scan state only from explicit scan commands or driver events. Interpret WrScanEnable as:
   - ScanEnable 0x00: Inquiry Scan and Page Scan disabled
   - ScanEnable 0x01: Inquiry Scan enabled; Page Scan disabled
   - ScanEnable 0x02: Page Scan enabled; Inquiry Scan disabled
   - ScanEnable 0x03: Inquiry Scan and Page Scan enabled
   WrPageScanActivity and WrPageScanType indicate Page Scan configuration, but do not prove that Page Scan was enabled. Page Scan enabled does not prove that it received RF scheduling time or received a remote Page over the air. If no explicit Page Scan command or driver event is present, report:
    "Page Scan state not observed."
   WrScanEnable configures BR/EDR Inquiry Scan and Page Scan only.
   It MUST NOT be used to determine whether LE scanning, LE initiating, LE Extended Create Connection or an existing LE ACL was enabled.
   Page Timeout Status 0x04 normally indicates that a locally initiated BR/EDR paging procedure did not complete. It does not prove that a remote device paged the local controller while Page Scan was disabled.
   Do not report "incoming pages were missed" from Page Timeout alone. Incoming BR/EDR reconnect evidence requires ConnectionReq, AcceptConnectionReq or synchronized OTA/controller reception evidence. 
   A Page Timeout may be attributed to the requested target only when the same explicit target BD_ADDR is decoded in the corresponding BR/EDR create/page transaction.
   BR/EDR Page Scan state MUST NOT override an explicitly established LE lifecycle. If the target has a successful LE completion event, analyze the LE lifecycle independently and report BR/EDR Page Scan observations as unrelated unless explicit target correlation exists.
2. Analyze explicit page scan configuration when available.
3. Report:
   - ScanEnable
   - Page Scan Interval
   - Page Scan Window
   - Page Scan Type
4. Page Scan analysis must be reported independently from ACL lifecycle analysis.
