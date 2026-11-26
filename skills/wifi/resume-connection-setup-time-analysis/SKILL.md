---
name: resume-connection-setup-time-analysis
description: Used to analyze the time needed to set up a Wi-Fi connection after PC resume.
metadata:
  avatar-domain: wifi
  avatar-display-name: Resume_connection_setup_time_analysis
  avatar-legacy-id: resume_connection_setup_time_analysis
---

1. List the key configuration and log lines in each of the Key steps categories below, and display all the log information contained in the log example provided by the user under Key steps and log example. Always include timestamps and the exact log text for any item you cite. Key steps categories to include and the kinds of log lines to extract
2. Each network resume time is calculated by the time difference between the keyword 'RESUME FLOW STARTED' and the following 'CONNECTED - to'.
3. Calculate every network resume time in the log, summarize the network resume time statistics by showing the average, and list all the resume times greater than 3 seconds.
