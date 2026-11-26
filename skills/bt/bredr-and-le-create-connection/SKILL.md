---
name: bredr-and-le-create-connection
description: Check the outgoing or incoming connection behavior.
metadata:
  avatar-domain: bt
  avatar-display-name: BREDR_and_LE_create_Connection
  avatar-legacy-id: BREDR_and_LE_create_Connection
---

0. Abort Condition
If Bluetooth_Connection_Lifecycle_Analysis is present in the current analysis session, stop immediately.
Return no findings, no conclusions, no recommendations and no root-cause assessment.
1. Clarify the latest connection info includes CreateConnection over BREDR connection or LE_CreateConnection over LE connection.
2. In Bluetooth LE Audio connection usage, we will observe the flow with below items.
    [CMD DEC]LE_ExtendedCreateConnection
    [CMD DEC]OpCode:               0x2043
    [EVT DEC]LE_EnhancedConnComplete
    [EVT DEC]Status:               0x00 (OK)
    [CMD DEC]CreateConnection
    [CMD DEC]OpCode:               0x0405
    [EVT DEC]ConnectionCompl
    [EVT DEC]Status:               0x00 (OK)
    ReadLocalSupportedCodecs
    LE_SetCigParameters
    [CMD DEC]OpCode:               0x2062
    LE_CreateCis
    [CMD DEC]OpCode:               0x2064
    LE_Setup_ISO_Data_Path
    [CMD DEC]OpCode:               0x206E
3. In Bluetooth LE Audio Auracast or "Shared Audio" usage, we will observe the flow with below items.
    [CMD DEC]LE_SetExtAdvParam
    [CMD DEC]OpCode:               0x2036
    LE_SetPeriodicAdvParam
    [CMD DEC]OpCode:               0x203E
    LE_SetExtAdvData
    [CMD DEC]OpCode:               0x2037
    LE_SetPeriodicAdvData
    [CMD DEC]OpCode:               0x203F
    LE_SetPeriodicAdvEnable
    [CMD DEC]OpCode:               0x2040
    LE_SetExtAdvEnable
    [CMD DEC]OpCode:               0x2039
    LE_Create_BIG
    [CMD DEC]OpCode:               0x2068
    LE_Setup_ISO_Data_Path
    [CMD DEC]OpCode:               0x206E
4. In Bluetooth LE HID connection usage, we will observe the flow with below items.
    [CMD DEC]LE_ExtendedCreateConnection
    [EVT DEC]LE_EnhancedConnComplete
5. In device is removed by end user, we will have below information.
    [EVT DEC]LE_RemDevFromWhiteList
6. In Bluetooth Classic headset connection usage, we will observe the flow with below items.
    [CMD DEC]CreateConnection
    [EVT DEC]ConnectionCompl
    [EVT DEC]Status:               0x00 (OK)
