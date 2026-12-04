# Contributing

[fork]: /fork
[pr]: /compare
[code-of-conduct]: CODE_OF_CONDUCT.md

Hi there! I'm thrilled that you'd like to contribute to this project. Your help is essential for keeping it great.

Please note that this project is released with a [Contributor Code of Conduct][code-of-conduct]. By participating in this project you agree to abide by its terms.

## Prerequisites

- Python 3.14.2+ for the pinned Home Assistant test dependencies
- A virtual environment (recommended)

The shipped integration keeps Python 3.13-compatible syntax. CI checks that
separately from the tests. The tests and mypy run twice: against the minimum
supported Home Assistant release, pinned in `requirements-test.txt`, and against
the latest release, pinned through Home Assistant's own `pytest-homeassistant`
package in `requirements-test-latest.txt`. Tests import the shared helpers from
`tests/ha_common.py`, which works with both test packages.

## Setup

1. [Fork][fork] and clone the repository
2. Create and activate a virtual environment:

   ```bash
   python -m venv venv
   source venv/bin/activate
   ```

3. Install test/dev dependencies:

   ```bash
   pip install -r requirements-test.txt
   ```

   Use `requirements-test-latest.txt` instead, in a separate environment, to
   test against the latest Home Assistant release. Do not install both test
   packages in one environment: they provide overlapping fixtures.

4. Install pre-commit hooks:

   ```bash
   pip install pre-commit
   pre-commit install
   ```

## Home Assistant devcontainer

The devcontainer follows the latest stable Home Assistant image. On opening or
rebuilding, a host-side Python script pulls `stable` and removes an outdated,
stopped container for this workspace so Dev Containers creates an updated one.
An active container is kept; use **Dev Containers: Rebuild Container** to update
it when convenient. A failed image pull keeps the cached environment available.
Docker and `python` must be on the host's PATH.

Home Assistant configuration remains in the bind-mounted `.ha-config` directory.
Start Home Assistant in the container with `hass -c /config`.

## Submitting a pull request

1. Create a new branch: `git checkout -b my-branch-name`
2. Make your changes. Your code will be automatically checked and formatted when you commit.
*If you need to run the checks manually:*

   ```bash
   pre-commit run --all-files
   ```

3. Run the tests:

   ```bash
   pytest
   ```

4. Push to your fork and [submit a pull request][pr]

Here are a few things you can do that will increase the likelihood of your pull request being accepted:

- Make sure the pre-commit hooks and `pytest` pass without errors.
- Write and update tests.
- Keep your change as focused as possible. If there are multiple changes you would like to make that are not dependent upon each other, consider submitting them as separate pull requests.
- Write a [good commit message](http://tbaggery.com/2008/04/19/a-note-about-git-commit-messages.html).

Work in Progress pull requests are also welcome to get feedback early on, or if there is something blocking you.

## State updates

See [state update rules](docs/state-updates.md) before changing coordinator merges,
control actions or MQTT measurement handling. Regression tests intentionally block
network calls while newer MQTT data, commands and sessions arrive.

## Real MQTT smoke test

The ordinary tests stub `aiomqtt` because the Home Assistant pytest plugin pins an
incompatible `paho-mqtt`. CI also runs a separate smoke test with real `aiomqtt`
and a disposable Mosquitto container. It covers subscriptions, retained messages,
payload handling, bursts across multiple topics, reconnect and shutdown during
reconnect. TLS certificate validation is outside this local transport test.

With Docker running, use a separate virtual environment:

```bash
python -m venv .venv-mqtt
source .venv-mqtt/bin/activate
pip install -r requirements-mqtt-test.txt
python -m unittest discover -s mqtt_smoke -v
```

The test exposes its broker on localhost only, uses a random port and removes
its own container on completion.

## Publishing a release

Before creating a release tag, update `custom_components/smappee_ev/manifest.json`
to the intended release version and commit it with the release changes. For
example, tag `v2026.11.0` requires manifest version `2026.11.0`.

The release workflow checks out the tag, verifies the manifest version and
builds `smappee_ev.zip` from that revision. It fails on a version mismatch
instead of publishing another revision or modifying `main`. Do not move a
published release tag; publish a corrected version with a new tag.

To check packaging locally from the intended release checkout:

```bash
python script/build_release.py --tag v2026.11.0 --output dist/smappee_ev.zip
```

## Resources

- [Home Assistant Developer Docs](https://developers.home-assistant.io/)
- [How to Contribute to Open Source](https://opensource.guide/how-to-contribute/)
- [Using Pull Requests](https://help.github.com/articles/about-pull-requests/)
- [GitHub Help](https://help.github.com)
