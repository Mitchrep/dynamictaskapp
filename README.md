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
2. Use the same 64-bit Python installation that can import `vicon_dssdk` 1.13. To check the default launcher, run `py -3 -c "from vicon_dssdk import ViconDataStream; print(ViconDataStream.Client().GetVersion())"`. If the package is available under a different Python, run that interpreter with `nexus_app.py`. Vicon supplies the package with the DataStream SDK installer.
3. In Nexus, open the participant’s session and go **Live**. Under **Capture Tools**, select **Device Data** and **Optical Camera Data**. Clear **Auto increment trial number** and keep **Permit overwrite of existing files** cleared. Clear competing automatic triggers for the first bench test.
4. In **Auto Capture Setup → Advanced**, enable **Start/Stop over network** and choose **Receive**. Choose **All** for the network interface or the interface you intend to use, and set the UDP port (default **30**). Click **Arm**, then the **Lock** beside it to stay armed between trials.
5. Double-click `Launch-Nexus.cmd`. Keep that window open. In the web app, open **Nexus setup** and enter the exact local Nexus session folder. Enter the DataStream plate IDs, hop and cut headings, and the UDP address matching the Nexus setup. Test `127.0.0.1` first. If Nexus does not respond on loopback, use the workstation’s IPv4 address for the receiving interface in both settings.
6. Run one rep per condition in a spare Nexus session. For each, click **Start trial**, confirm Nexus is recording, perform the movement, then click **Stop trial**. Verify the exact trial name and the files in Nexus. Compare the three feedback calculations with the corresponding exported force traces before collecting participant data.

Use Nexus’s ground-referenced X/Y axes for the heading, with +X at 0°, +Y at 90°, −X at 180° and −Y at −90°. Enter the direction of the hop and the direction of exit from the cut plate independently. Confirm the IDs by loading each plate while checking Nexus and the resulting feedback. If the ID is absent, the app shows the IDs DataStream returned. For a hop on one plate, leave the landing plate field empty. For two plates, enter both IDs and keep the landing plate unloaded until touchdown.

Nexus Receive mode uses the open session folder. The app sends the trial name by UDP and checks that a matching nonempty optical capture file appeared after Stop. The confirmation is a file check, so check Nexus if the app says **Verify in Nexus** or the session has a delayed write. The app rejects duplicate trial names found in the configured folder. Nexus should be set to disallow overwrite as well. Use **New session** at the next participant and set the corresponding session folder.

## Feedback calculations

- **Drop jump.** Detect the first ground contact, rebound toe-off and subsequent landing. Height is `9.80665 × flight time² ÷ 8`, using seconds and converting metres to centimetres. The estimate assumes the centre of mass is at the same height at takeoff and landing.
- **Forward hop.** Start on the plate with the athlete stationary for at least 0.4 s. Integrate baseline-corrected horizontal GRF projected along the hop heading up to toe-off, divide by mass to estimate forward takeoff velocity, then multiply by flight time. When body mass is blank, the app estimates mass from the standing vertical force. The display estimates forward centre-of-mass displacement **during flight**. For a tape-measure equivalent, use the foot positions at takeoff and landing.
- **90° jump-cut.** Integrate the signed ground reaction force along the configured cut heading from initial contact to toe-off. Ground contact time is the duration of that same interval. Positive impulse points towards the configured exit. The app compares each rep with the previous recorded result for that task when both values are available.

Vicon's force-on-plate vectors are inverted to get ground reaction force on the athlete. The app uses all SDK force subsamples, computes their rate from the camera frame rate and subsample count, and withholds feedback if frames are dropped or the relevant events are incomplete. The initial 20 N threshold is adjustable in **Nexus setup**. The app keeps the current activity and rep feedback in the browser on that workstation. Nexus holds the acquisition files.

### References

- [Vicon Nexus 2.20 Capture tools](https://vicon-help.atlassian.net/wiki/spaces/Nexus220/pages/897715909/Capture+tools)
- [Vicon UDP capture packet format](https://vicon-help.atlassian.net/wiki/spaces/Nexus219/pages/673088872/UDP+capture+broadcast+trigger)
- [Vicon DataStream SDK 1.13 Python quick start](https://vicon-help.atlassian.net/wiki/spaces/DSSDK113/pages/726007845/Vicon+DataStream+SDK+Quick+Start+Guide+for+Python)

Run the synthetic tests with `py -3 -m unittest -v`.
