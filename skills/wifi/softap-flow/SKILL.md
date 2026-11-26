---
name: softap-flow
description: Used to analysis the generic Wi-Fi SoftAP connectivity flow
metadata:
  avatar-domain: wifi
  avatar-display-name: SoftAP_flow
  avatar-legacy-id: SoftAP_flow
---

1. use "SoftAP Supported Channels" Skill to check which channels are available for SoftAP enablement.
2. Check if SoftAP is trigger by OS, the log example as below:
"Got Command (M1 Message) TASK_START_AP"
"Start as soft AP: 1": Here "1" means SoftAP start, if "0", it means P2P GO start and we need to use “WFD P2P Flow” skill.

[VIF_MANAGER] [SPECIAL] [vifMgrChangeGoToSoftApAPI]: : Changing GO VIF from GO port type to Soft-AP port type

3. SoftAP channel select, the log example as below:
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] Dumping Operating channel list:
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |-channel-|--band--|--bandwidth--|-------channel priority--------|-cost-val-|
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |    36   | 5.2GHz |   80mhz     |   FORCED_EXT_API                    |    59    |        ----- > "FORCED_EXT_API" means OS/APP force configurate channel for SoftAP
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |    36   | 5.2GHz |   80mhz     |   ACTIVE_PRIMARY_BSS_HB             |    59    |   ----- > "ACTIVE_PRIMARY_BSS_HB" means currently BSS channel is 36
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |    44   | 5.2GHz |   40mhz     |        HB                         |    82    |
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |   157   | 5.2GHz |   40mhz     |        HB                         |    72    |
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |    40   | 5.2GHz |   40mhz     |        HB                         |    65    |
[prvChSelBestChDumpOperatingChannelList]:  [bestChSel] |   157   | 5.2GHz |   80mhz     |        HB                         |    60    |
[mvmManagerFindSimilarPhyConfig]:  Channel requirements: control channel 36 (5.2GHz), center frequency 36, bandwidth 2
[vifMgrChSelIsGoRegulatoryAllowedChannelFromChFeatures]:: requested channel 36 is active in Eeprom, allowed for GO activation        ---- > check if channel 36 is allowed or not, if not allowed, please check the "SoftAP Supported Channels" skill and check why.
[prvChSelFindFirstValidGoOperatingChannel]:  chosen channel: channel:36, band:1, bandwidth:80mhz, priority:2    -----> SoftAP select channel 36, 5Ghz, 80Mhz

4. check Authentication and Association (AUTH_REQ/AUTH_RSP, ASSOC_REQ/ASSOC_RSP, EAPOL messages, 4‑way handshake lines)
        [GO_VIF] [SPECIAL] [goVifClientCtrlHandleRxMgmtFrameApi]: : Received Auth request from a new Client Address
        [OSC] [SPECIAL] [osal::CCmdTask::completeTask]:Completing Task (M4 Message) TASK_SEND_AP_ASSOCIATION_RESPONSE with indication
        [CNCT_FLOW] [SPECIAL] [prvRxSecurityVerifyMpdu]:EAPOL RECEIVED
        [CNCT_FLOW] [SPECIAL] [prvTxScdSendPacket]:EAPOL TRANSMIT
5. Check disconnection or deauth, it come from OS or another P2P device
