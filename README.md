# Dynamic Tasks · Strength × ACL

This Windows app runs the five Strength × ACL dynamic tasks. Each session shuffles the five conditions once. Use the task list or **Next condition** to move through that order, and select any rep directly. Each condition has four rep slots. Rep 01 is marked **Calibration** and sends that note to Nexus.

| Condition | Nexus trial names | Feedback after Stop |
| --- | --- | --- |
| Single-leg drop vertical jump | `sldj_01`–`sldj_04` | Rebound jump height (cm) and flight time (ms) |
| Maximal forwards hop | `fwdhop_01`–`fwdhop_04` | Estimated forward hop distance (cm) and flight time (ms) |
| Jump to cut 90° | `jumpcut90_01`–`jumpcut90_04` | Signed lateral impulse (N·s), ground contact time (ms) and change from the previous rep when available |
| Anticipated right cut | `anticipatedCODR_01`–`anticipatedCODR_04` | Signed cutting impulse on FP3 (N·s) |
| Unanticipated cut | `unanticipatedCODR_01`–`unanticipatedCODR_04` | Signed cutting impulse on FP3 (N·s). Use the existing external cue setup. |

## Open the prototype

Double-click `index.html`, complete the simulated **Static trial**, then use **Start trial** and **Stop trial**. Simulation uses sample values.

## Set up the Nexus workstation

1. Copy this folder to the workstation’s local drive, or download and extract it from GitHub. Keep the project files together.
2. Install the 64-bit Vicon DataStream SDK. This bridge uses the SDK's native C API from `C:\Program Files\Vicon\DataStream SDK\Win64\C`; it does not need a Python `vicon_dssdk` package. If the SDK is installed elsewhere, set `VICON_DATASTREAM_C_PATH` to that `Win64\C` folder before launching.
3. In Nexus, select the **MitchR_lab** or **Romano_Treadmill** system configuration, open the participant’s session, and go **Live**. In **Capture Tools → Trial Type**, select **Dynamic Tasks All Data**. Import `Dynamic Tasks All Data.TrialTypes` from the configuration menu if needed. This enables **Device Data** (force plates and EMG), **Optical Camera Data** (raw markers) and **Video Camera Data** (reference video), with automatic numbering and overwrite off. Keep the required devices and cameras active in Nexus for both static and dynamic trials.
4. In **Auto Capture Setup → Advanced**, enable **Start/Stop over network** and choose **Receive**. Choose **All** for the network interface or the interface you intend to use, and set the UDP port (default **30**). Click **Arm**, then the **Lock** beside it to stay armed between trials.
5. Double-click `Launch-Nexus.cmd`. It opens the local app in Microsoft Edge. Keep the command window open. The app connects to `localhost:801` and continuously displays live forces from the currently selected Nexus System before a trial starts. Switching between **MitchR_lab** and **Romano_Treadmill** in Nexus changes the active feed; the app automatically discovers that system's force plates. On this workstation DataStream indices 1, 2, 3, 4 map to Nexus's physical FP4, FP3, FP1, FP2. The app displays the Nexus labels and uses those labels for feedback, so the fixed FP3 assignments read physical Nexus FP3. The force-plate assignment is FP3 for the drop jump, forward-hop takeoff and landing, 90° jump-cut, anticipated COD and unanticipated COD. The app restores its force-plate settings to FP3 at every launch. An unloaded but active plate should still return near-zero samples; if the app reports no force samples, check that the force-plate device rows are active in Nexus. In **Nexus setup**, choose the exact participant or pilot session folder that is open there, then enter the hop and cut headings. If the UDP address is `127.0.0.1`, the app sends each uniquely identified trigger to all local interfaces bound by Nexus on the selected receive port.
6. Click **Static trial** next to **Nexus setup**. With the participant standing still with one foot on FP3 and one on FP4, keep still for at least 1 second before using **Stop static trial**. Nexus saves the trial as `static01`. The app unlocks the randomised tasks once it finds the saved device file (`static01.x1d`) in the selected session. It displays and fills in Nexus setup with the combined FP3 and FP4 mass estimate when the final 1 second contains quiet standing. An existing saved `static01` in the same session can be selected again; if it lacks a verified quiet-standing mass window, **Repeat static trial** saves a new capture as `static01_retryNN` while keeping the original.
7. Run one rep per condition in a spare Nexus session. For each, click **Start trial**, confirm Nexus is recording, perform the movement, then click **Stop trial**. Verify the trial name and available data in Nexus. Reference video can be stored on Nexus's configured video drives. Raw optical marker data can be reconstructed and labelled in Nexus for analysis. If force feedback is missing or the capture has dropped DataStream frames, choose **Retry this rep**. The app keeps the original Nexus capture and saves the retry with a unique `_retryNN` suffix; only a retry with all required metrics counts toward the four reps.

Use Nexus’s ground-referenced X/Y axes for the headings, with +X at 0°, +Y at 90°, −X at 180° and −Y at −90°. The anticipated and unanticipated cuts use a shared heading of 45° by default. Adjust it if the exit is oriented differently in the lab. The jump-cut heading is independent. All force feedback uses physical Nexus FP3, including hop takeoff and landing.

Nexus Receive mode saves each trial in the participant or pilot session folder currently open in Nexus. The app sends the trial name by UDP and waits up to 20 seconds for the file to settle after Stop. It checks the device file for the static and the optical file for each dynamic trial. Choose the same folder in **Nexus setup**. The app rejects existing trial names to avoid overwriting captures. Use **New session** at the next participant and choose the corresponding session folder.

## Feedback calculations

- **Drop jump.** Detect the first ground contact, rebound toe-off and subsequent landing. Height is `9.80665 × flight time² ÷ 8`, using seconds and converting metres to centimetres. The estimate assumes the centre of mass is at the same height at takeoff and landing.
- **Forward hop.** Start on the plate with the athlete stationary for at least 0.4 s. Integrate baseline-corrected horizontal GRF projected along the hop heading up to toe-off, divide by mass to estimate forward takeoff velocity, then multiply by flight time. When body mass is blank, the app estimates mass from the standing vertical force. The display estimates forward centre-of-mass displacement **during flight**. For a tape-measure equivalent, use the foot positions at takeoff and landing.
- **Cuts.** Integrate the signed horizontal ground reaction force from FP3 along the configured exit heading, from initial contact to toe-off. The anticipated and unanticipated cuts use the COD heading. The 90° jump-cut uses its own heading and also reports ground contact time and change from the previous rep. Positive impulse points towards the configured exit.

Vicon's force-on-plate vectors are inverted to get ground reaction force on the athlete. The app uses all SDK force subsamples, computes their rate from the camera frame rate and subsample count, and withholds feedback if frames are dropped or the relevant events are incomplete. The initial 20 N threshold is adjustable in **Nexus setup**. The app keeps the current activity and rep feedback in the browser on that workstation. Nexus holds the acquisition files.

### Forward hop performance feedback

- **Rep-to-rep cue.** Compare each recorded hop with the previous recorded hop that returned a distance. A change of 10 cm or more is flagged **Longer** or **Shorter** when the available ranges also separate in that direction. Smaller shifts display **Similar**. An unclear force event or an apparent change with inconclusive ranges displays **Check change**. The 10 cm cutoff is an operator cue for gross changes. It does not determine which trials count for the study.
- **Estimated range.** The app measures unloaded force variation midway through flight and uses it to vary the force thresholds for takeoff and landing. It also allows a half sample per event at the slower of the recorded and configured effective force rates. The revised takeoff time determines both the end of force integration and the start of flight time. A poorly resolved threshold crossing can leave the distance visible with timing flagged as unclear.
- **Hardware setup.** Expand **Forward hop uncertainty** in **Nexus setup**. Choose the BMS600900 preset only if you confirm the takeoff plate model. AMTI publishes typical values of ±0.5% of applied load for measurement accuracy and ±0.2% for crosstalk above its 50 lb (about 222 N) specification floor. The preset uses these figures as sensitivity allowances for force scale and vertical-to-forward leakage after standing-baseline subtraction. Use custom allowances when you have plate-specific calibration results. Actual unloaded force variation helps assess timing separately from those load specifications.
- **Acquisition.** Enter the effective force rate only when you know it. The Vicon stream can have more samples than the amplifier supplies. AMTI lists up to 1,200 Hz/channel for the Optima-SC, for example. Select **Analogue via Vicon Lock Lab** only for that signal path and enter the calibrated forward and vertical sensitivities in N/V. For two plates, use the larger effective vertical sensitivity. The app uses Vicon’s 10 mV figure as a voltage sensitivity allowance and keeps the larger of that allowance and the noise already observed in the trace. Select **AMTI digital** for a digital connection. This excludes the Vicon analogue conversion term.
- **Interpretation.** Unconfirmed hardware settings produce a **Partial range**. Configured ranges are instrument and event-detection sensitivity estimates for the configured inputs, with no assigned coverage probability. They exclude athlete variability, landing technique, and any uncertainty in a manually entered body mass. When mass comes from quiet standing, the app propagates the included vertical force scale and noise allowances into that estimate. Check synchronization when using separate plates. Pilot the display before using it as a protocol criterion.

### References

- [Vicon Nexus 2.20 Capture tools](https://vicon-help.atlassian.net/wiki/spaces/Nexus220/pages/897715909/Capture+tools)
- [Vicon UDP capture packet format](https://vicon-help.atlassian.net/wiki/spaces/Nexus220/pages/897713759/UDP+capture+broadcast+trigger)
- [Vicon DataStream SDK 1.13 Developer's Guide](https://help.vicon.com/download/attachments/726007858/Vicon%20DataStream%20SDK%20Developer%27s%20Guide.pdf)
- [AMTI BMS600900 specifications](https://www.amti.biz/product/bms600900/)
- [AMTI Optima-SC amplifier specifications](https://www.amti.biz/product/optima-sc/)
- [Vicon Lock Lab metrological performance](https://help.vicon.com/download/attachments/15052377/Vicon%20Vantage%20Reference%20Guide.pdf#page=203)

Run the synthetic tests with `py -3 -m unittest -v`.
