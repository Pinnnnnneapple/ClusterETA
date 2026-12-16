# Contributing

Use synthetic fixtures and avoid references to actual sites, people, datasets or job IDs. Add a regression test for every parser or state change. Run `python3 -B -m unittest` on macOS or Linux and `./build.sh` for native changes on macOS. Include the OS, Python version and any unverified platforms when reporting results. A passing parser test only verifies the supplied format. Label real-cluster validation separately.

Keep SSH queries read-only and test demo mode without network access. Do not add automatic package installation, telemetry or credential storage. Check [adapter contracts](docs/ADAPTERS.md) before adding scheduler or progress support.
