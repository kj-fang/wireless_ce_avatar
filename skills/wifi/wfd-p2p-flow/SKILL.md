---
name: wfd-p2p-flow
description: Used to analysis the generic Wi-Fi Direct P2P connectivity flow
metadata:
  avatar-domain: wifi
  avatar-display-name: WFD P2P Flow
  avatar-legacy-id: wfd_p2p_flow
---

WiFi Driver P2P connection flow are listed below along with the log example.
If firmware crash UMAC/LMAC//TCM errors are present in the failed log, prioritize those fields in Key evidence and include the full UMAC/TCM blocks as raw lines, including: driver, firmware version, legacy_alon_nic_identify, rtStatus, LOGPC, timestamp(s), and the full quoted UMAC/LMAC/TCM blocks.
1. Device Initialization (MAC/PHY and device ID lines).
  - The device hardware is identified and initialized with MAC and PHY configurations.
  - Log should contains the information below:
    [ALON         ][12] [S] legacy_alon_nic_identify [186]: HW identification: macId = 0x47, phyId = 0x112, macStep = 0x2, phyStep = 0x2, phyDash = 0x0, phyFlavor = 0x0, isPhyCdb = 0x0, isPhyJacket = 0x0, deviceId = 0x272b
    [ALON         ][12] [S] legacy_alon_nic_identify Identified GALE_C
    [ALON         ][12] [S] legacy_alon_nic_identify GALE_C: MAC_ID: 0x47, MAC_STEP: MAC_STEP_C, PHY: FMP2 0x112, PHY_STEP: RADIO_STEP_C
2. OS issue to SCAN and driver detemined MCC according to country info from APs' beacons. check skill "drs_mcc_analysis" for more details.
  [prvLarStoreCurrentMcc]: : LarEnable: 1, CurrMCC: 0x5553 (US), UEFI exist: 0, bWfaPunctEnabledUSA: 0, set bEhtPuncturingRegulatoryValid 1
3. OS issue to P2P discover "Got Command (M1 Message) TASK_P2P_DISCOVERY" and check if Probe response from another WFD device. For example:
  [OSC] [SPECIAL] [CPort::handleOid]:Got Command (M1 Message) TASK_P2P_DISCOVERY[5][0x5] (p-0x1, DEVICE, TransId-1711[0x6AF])
  [MGMTFRAME] [SPECIAL] [hmfmEvRxMgmtFrame]:PROBE_RX - 06:B9:E3:4F:6B:26, channel 1  , band 2.4GHz, RSSI -59, rate  6Mbps, seq 290 qbss:-1, qbss-mclm:-1 "DIRECT-"
4. P2P Provision Discovery flow or P2P GO negotiation flow.
  Check if request and response are sent or received.
  [SPECIAL] [CCoreIndicationsObserver::printHandlingInfo]:[OSC] [SPECIAL]coreInd: CORE_INDICATION_P2P_PROVISION_DISCOVERY_REQUEST_SEND
  [SPECIAL] [CCoreIndicationsObserver::printHandlingInfo]:[OSC] [SPECIAL]coreInd: CORE_INDICATION_P2P_RECEIVED_PROVISION_DISCOVERY_RESPONSE
  [SPECIAL] [CCoreIndicationsObserver::printHandlingInfo]:[OSC] [SPECIAL]coreInd: CORE_INDICATION_P2P_GON_REQUEST_SEND
  [SPECIAL] [CCoreIndicationsObserver::printHandlingInfo]:[OSC] [SPECIAL]coreInd: CORE_INDICATION_P2P_RECEIVED_GON_RESPONSE

  Check if driver RX path was intercepted due to peerGroup 0 port closed/detainer active, so the WFD layer couldn't receive, example from log:
  [RXDATA] [SPECIAL] [rxPacketProcessValidMpduFrameApi]: : Rx port is closed - detaining data and action frames packet
  Detainer for peerGroupId: 0 is full - drop packet
5. Check current wifi device is WFD_GO or WFD Client.
  This "WFD_GO" means current wifi device is GO mode, another device will try to connect to this GO:
  [VIF_MANAGER] [SPECIAL] [vifMgrPrintVifsInfo]:vifMgrPrintVifsInfo | 2  |    0x0002    |     WFD_GO |      WFD_GO |   3  |  0xFF |     0xFF    |  0xFF  |    0xFF    | Address(BE:F1:05:AE:C7:A7)

  This "WFD_Client" means current wifi device is P2P Client mode, it will try to connect to another  P2P device(GO):
  [VIF_MANAGER] [SPECIAL] [vifMgrPrintVifsInfo]:vifMgrPrintVifsInfo | 2  |    0x0002    | WFD_CLIENT |  WFD_CLIENT |   3  |  0xFF |     0xFF    |  0xFF  |    0xFF    | Address(EA:BF:E1:F1:45:64)
6. If GO mode, check is softap or P2P GO:
  "Start as soft AP:", 0 means P2P GO, 1 means SoftAP.
  OS trigger "TASK_START_AP" and select the channel of GO:
  Here we need to check if channel of GO follow BSS channel. If no, why ?
  [VIF_MANAGER] [SPECIAL] [prvChSelFindFirstValidGoOperatingChannel]:  chosen channel: channel:36, band:1, bandwidth:40mhz, priority:3

  If P2P Client mode, check if OS trigger connect task:
  Got Command (M1 Message) TASK_CONNECT[6][0x6] (p-0x3, CLIENT, TransId-4625[0x1211])
7. If GO mode, check Authentication and Association (AUTH_REQ/AUTH_RSP, ASSOC_REQ/ASSOC_RSP, EAPOL messages, 4‑way handshake lines)
  [GO_VIF] [SPECIAL] [goVifClientCtrlHandleRxMgmtFrameApi]: : Received Auth request from a new Client Address
  [OSC] [SPECIAL] [osal::CCmdTask::completeTask]:Completing Task (M4 Message) TASK_SEND_AP_ASSOCIATION_RESPONSE with indication
  [CNCT_FLOW] [SPECIAL] [prvRxSecurityVerifyMpdu]:EAPOL RECEIVED
  [CNCT_FLOW] [SPECIAL] [prvTxScdSendPacket]:EAPOL TRANSMIT

  If P2P Client mode, check Authentication and Association (AUTH_REQ/AUTH_RSP, ASSOC_REQ/ASSOC_RSP, EAPOL messages, 4‑way handshake lines)
    TRANSITION: CVC_SM_SENDING_AUTH ==> CVC_SM_WAIT_FOR_AUTH_RSP
    TRANSITION: CVC_SM_WAIT_FOR_AUTH_RSP ==> CVC_SM_SENDING_ASSOC
    TRANSITION: CVC_SM_SENDING_ASSOC ==> CVC_SM_WAIT_FOR_ASSOC_RSP
    TRANSITION: CVC_SM_WAIT_FOR_ASSOC_RSP ==> CVC_SM_CONNECTED
    EAPOL TRANSMIT
    EAPOL RECEIVED
8. Connection Establishment (WDI_IND_ASSOC_RESULT or similar success/failure lines).
  Check if there is any missed beacon issue.

9. Link and Resource Management (resource allocation and CCR_SM_* transitions).
10. Check disconnection or deauth, it come from OS or another P2P device.
  For example, if GO mode, check if Client is inactive:
  Client * has pending Tx packets and is inactive
