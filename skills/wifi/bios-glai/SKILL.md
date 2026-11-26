---
name: bios-glai
description: Check GLAI configuration in BIOS
metadata:
  avatar-domain: wifi
  avatar-display-name: GLAI
  avatar-legacy-id: bios_GLAI
---

1. Check Successful read of table GLAI.
2. Show the number of Revision, DomainType, and GuidLockStaus. example: "GLAI table found = Revision 0 DomainType 7 GuidLockStaus 1"
3. If the GuidLockStaus is 1, it indicates that the GUID is locked; if 2, it indicates that the GUID is in test mode; if 0, it indicates that the GUID is unlocked.
4. Warning when set to 0 (unlocked), All BIOS features settings will not be effective.
5. The revision only support Revision 0, and DomainType 7 for WiFi; DomainType 12 for Bluetooth.
