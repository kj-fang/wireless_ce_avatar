---
name: bluetooth-device-yb-lost
description: Analyze any unexpected driver or FW error which leads Bluetooth device crash in OS mode
metadata:
  avatar-domain: bt
  avatar-display-name: Bluetooth_device_YB_Lost
  avatar-legacy-id: Bluetooth_device_YB_Lost
---

1. If the design pass schematic review and layout review, we also need to confirm the problem is not single or specific unit. This indicates it is low risk on HW design related.
2. We would expect proper PLDR, FLR and product reset without problem. It will guarantee the fundamental function for error recovery.
3. Match the latest error timing and analyze the possible problem information to disclose the finding.
