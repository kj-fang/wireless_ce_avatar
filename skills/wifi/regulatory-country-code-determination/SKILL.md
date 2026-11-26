---
name: regulatory-country-code-determination
description: Used to check which country MCC code that WIFI driver applied. WIFI driver would apply the country specific regulation in this location.
metadata:
  avatar-domain: wifi
  avatar-display-name: Regulatory Country Code Determination
  avatar-legacy-id: regulatory_country_code_determination
---

1. During the 11d scans, WIFI driver would check country info from APs' beacons and then determine where the current country is in this location.
2. Check and list the CurrMCC from the log with keyword "prvLarStoreCurrentMcc to see which country that WIFI driver applied :
  CurrMCC: 0x5457 (TW) means MCC code 0x5457 is an ACII code for Taiwan".
  0x3030 and 0x5a5a are the default value as driver started.
  catch the latest CurrMCC before connection to see which MCC code driver applied for the connection.
  [prvLarStoreCurrentMcc]: : LarEnable: 1, CurrMCC: 0x5457 (TW), UEFI exist: 0, bWfaPunctEnabledUSA: 0, set bEhtPuncturingRegulatoryValid 1
3. Driver allow user to set specific MCC code for a test mode. you can check the MCC source from log with keyword "[larMccCmdCB]: : source is".
    If the MCC source is 0x9, it means the MCC code was set by user through MCC API, not determined by driver according to country info from APs' beacons. This is usually used for testing purpose to verify if the driver can apply correct regulation according to different MCC code.
    [larMccCmdCB]: : source is = 0x9
    typedef enum _LARI_API_MCC_SOURCE_VER_2
    {
      MCC_SOURCE_ME                       = 0x1,
      MCC_SOURCE_BIOS                     = 0x2,
      MCC_SOURCE_3G_LTE_HOST              = 0x3,
      MCC_SOURCE_3G_LTE_DEVICE            = 0x4,
      MCC_SOURCE_11D                      = 0x5,
      MCC_SOURCE_BIOS_LOW_PRIO            = 0x6,
      MCC_SOURCE_DEFAULT                  = 0x7,
      MCC_SOURCE_UNINITIALIZED            = 0x8,
      MCC_SOURCE_MCC_API                  = 0x9,
      MCC_SOURCE_GETTING_CURRENT_PROFILE  = 0x10,
      MCC_SOURCE_GETTING_MCC_TEST_MODE    = 0x11,
    } LARI_API_MCC_SOURCE_VER_2;
