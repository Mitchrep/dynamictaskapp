# Dynamic Tasks · Strength × ACL

This Windows app runs the five Strength × ACL dynamic tasks. Each session shuffles the five conditions once. Use the task list or **Next condition** to move through that order, and select any rep directly. Each condition has four rep slots. Rep 01 is marked **Calibration** and sends that note to Nexus.

| Condition | Nexus trial names | Feedback after Stop |
| --- | --- | --- |
| Single-leg drop vertical jump | `sldj_01`–`sldj_04` | Rebound jump height (cm) and flight time (ms) |
| Maximal forwards hop | `fwdhop_01`–`fwdhop_04` | Estimated forward hop distance (cm) and flight time (ms) |
| Jump to cut 90° | `jumpcut90_01`–`jumpcut90_04` | Signed lateral impulse (N·s), ground contact time (ms) and change from the previous rep when available |
| Anticipated right cut | `anticipatedCODR_01`–`anticipatedCODR_04` | Capture only |
| Unanticipated cut | `unanticipatedCODR_01`–`unanticipatedCODR_04` | Capture only. Use the existing external cue setup. |

## Open the prototype

Double-click `index.html` and use **Start trial**, then **Stop trial**. The numbers in Simulation mode are sample values.

## Set up the Nexus workstation

1. Copy this folder to the workstation’s local drive, or download and extract it from GitHub. Keep the project files together.
2. Install the 64-bit Vicon DataStream SDK. This bridge uses the SDK's native C API from `C:\Program Files\Vicon\DataStream SDK\Win64\C`; it does not need a Python `vicon_dssdk` package. If the SDK is installed elsewhere, set `VICON_DATASTREAM_C_PATH` to that `Win64\C` folder before launching.
3. In Nexus, select the **MitchR_lab** or **Romano_Treadmill** system configuration, open the participant’s session, and go **Live**. Under **Capture Tools**, select **Device Data** and **Optical Camera Data**. Clear **Auto increment trial number** and keep **Permit overwrite of existing files** cleared. Clear competing automatic triggers for the first bench test.
4. In **Auto Capture Setup → Advanced**, enable **Start/Stop over network** and choose **Receive**. Choose **All** for the network interface or the interface you intend to use, and set the UDP port (default **30**). Click **Arm**, then the **Lock** beside it to stay armed between trials.
5. Double-click `Launch-Nexus.cmd`. It opens the local app in Microsoft Edge. Keep the command window open. The app connects to `localhost:801` and continuously displays live forces from the currently selected Nexus System before a trial starts. Switching between **MitchR_lab** and **Romano_Treadmill** in Nexus changes the active feed; the app automatically discovers that system's force plates. Plate fields use Nexus's visible numbering (FP1 is app plate 1, FP2 is 2, etc.). An unloaded but active plate should still return near-zero samples; if the app reports no force samples, check that the force-plate device rows are active in Nexus. In **Nexus setup**, choose the existing participant or pilot session folder that is open in Nexus, then enter the force plate numbers, hop and cut headings, and the UDP address matching the Nexus setup. The picker opens at `D:\Mitch Repsevicius` when that folder exists. Test `127.0.0.1` first. If Nexus does not respond on loopback, use the workstation’s IPv4 address for the receiving interface in both settings.
6. Run one rep per condition in a spare Nexus session. For each, click **Start trial**, confirm Nexus is recording, perform the movement, then click **Stop trial**. Verify the exact trial name and the files in Nexus. Compare the three feedback calculations with the corresponding exported force traces before collecting participant data.

Use Nexus’s ground-referenced X/Y axes for the heading, with +X at 0°, +Y at 90°, −X at 180° and −Y at −90°. Enter the direction of the hop and the direction of exit from the cut plate independently. Confirm the IDs by loading each plate while checking Nexus and the resulting feedback. If the ID is absent, the app shows the IDs DataStream returned. For a hop on one plate, leave the landing plate field empty. For two plates, enter both IDs and keep the landing plate unloaded until touchdown.

Nexus Receive mode saves each trial in the participant/pilot session folder currently open in Nexus. The app sends the trial name by UDP and checks the selected folder for a matching nonempty optical capture file after Stop; it does not copy or write Nexus acquisition files itself. Choose the same existing folder in **Nexus setup** so the save check watches the correct location. Check Nexus if the app says **Verify in Nexus** or the session has a delayed write. The app rejects duplicate trial names found in the selected folder. Nexus should be set to disallow overwrite as well. Use **New session** at the next participant and choose the corresponding session folder.

## Feedback calculations

- **Drop jump.** Detect the first ground contact, rebound toe-off and subsequent landing. Height is `9.80665 × flight time² ÷ 8`, using seconds and converting metres to centimetres. The estimate assumes the centre of mass is at the same height at takeoff and landing.
- **Forward hop.** Start on the plate with the athlete stationary for at least 0.4 s. Integrate baseline-corrected horizontal GRF projected along the hop heading up to toe-off, divide by mass to estimate forward takeoff velocity, then multiply by flight time. When body mass is blank, the app estimates mass from the standing vertical force. The display estimates forward centre-of-mass displacement **during flight**. For a tape-measure equivalent, use the foot positions at takeoff and landing.
- **90° jump-cut.** Integrate the signed ground reaction force along the configured cut heading from initial contact to toe-off. Ground contact time is the duration of that same interval. Positive impulse points towards the configured exit. The app compares each rep with the previous recorded result for that task when both values are available.

Vicon's force-on-plate vectors are inverted to get ground reaction force on the athlete. The app uses all SDK force subsamples, computes their rate from the camera frame rate and subsample count, and withholds feedback if frames are dropped or the relevant events are incomplete. The initial 20 N threshold is adjustable in **Nexus setup**. The app keeps the current activity and rep feedback in the browser on that workstation. Nexus holds the acquisition files.

### Forward hop performance feedback

- **Rep-to-rep cue.** Compare each recorded hop with the previous recorded hop that returned a distance. A change of 10 cm or more is flagged **Longer** or **Shorter** when the available ranges also separate in that direction. Smaller shifts display **Similar**. An unclear force event or an apparent change with inconclusive ranges displays **Check change**. The 10 cm cutoff is an operator cue for gross changes. It does not determine which trials count for the study.
- **Estimated range.** The app measures unloaded force variation midway through flight and uses it to vary the force thresholds for takeoff and landing. It also allows a half sample per event at the slower of the recorded and configured effective force rates. The revised takeoff time determines both the end of force integration and the start of flight time. A poorly resolved threshold crossing can leave the distance visible with timing flagged as unclear.
- **Hardware setup.** Expand **Forward hop uncertainty** in **Nexus setup**. Choose the BMS600900 preset only if you confirm the takeoff plate model. AMTI publishes typical values of ±0.5% of applied load for measurement accuracy and ±0.2% for crosstalk above its 50 lb (about 222 N) specification floor. The preset uses these figures as sensitivity allowances for force scale and vertical-to-forward leakage after standing-baseline subtraction. Use custom allowances when you have plate-specific calibration results. Actual unloaded force variation helps assess timing separately from those load specifications.
- **Acquisition.** Enter the effective force rate only when you know it. The Vicon stream can have more samples than the amplifier supplies. AMTI lists up to 1,200 Hz/channel for the Optima-SC, for example. Select **Analogue via Vicon Lock Lab** only for that signal path and enter the calibrated forward and vertical sensitivities in N/V. For two plates, use the larger effective vertical sensitivity. The app uses Vicon’s 10 mV figure as a voltage sensitivity allowance and keeps the larger of that allowance and the noise already observed in the trace. Select **AMTI digital** for a digital connection. This excludes the Vicon analogue conversion term.
- **Interpretation.** Unconfirmed hardware settings produce a **Partial range**. Configured ranges are instrument and event-detection sensitivity estimates for the configured inputs, with no assigned coverage probability. They exclude athlete variability, landing technique, and any uncertainty in a manually entered body mass. When mass comes from quiet standing, the app propagates the included vertical force scale and noise allowances into that estimate. Check synchronization when using separate plates. Pilot the display before using it as a protocol criterion.

### References

- [Vicon Nexus 2.20 Capture tools](https://vicon-help.atlassian.net/wiki/spaces/Nexus220/pages/897715909/Capture+tools)
- [Vicon UDP capture packet format](https://vicon-help.atlassian.net/wiki/spaces/Nexus219/pages/673088872/UDP+capture+broadcast+trigger)
- [Vicon DataStream SDK 1.13 Developer's Guide](https://help.vicon.com/download/attachments/726007858/Vicon%20DataStream%20SDK%20Developer%27s%20Guide.pdf)
- [AMTI BMS600900 specifications](https://www.amti.biz/product/bms600900/)
- [AMTI Optima-SC amplifier specifications](https://www.amti.biz/product/optima-sc/)
- [Vicon Lock Lab metrological performance](https://help.vicon.com/download/attachments/15052377/Vicon%20Vantage%20Reference%20Guide.pdf#page=203)

Run the synthetic tests with `py -3 -m unittest -v`.
