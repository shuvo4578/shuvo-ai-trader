# AI Trader

A Termux-local Python trading research and automation project for Capital.com. It combines a multi-agent analysis pipeline, market and account adapters, risk checks, a local dashboard, and an auditable trade lifecycle. The project supports observation-only operation as well as separately configured demo and live modes.

## Highlights

- Entry, management, news, and risk-focused agent components using an OpenAI-compatible model endpoint.
- Capital.com REST integration for account, market data, and order lifecycle operations.
- Instrument eligibility, quote freshness, trade-risk limits, and order preflight checks.
- Local web dashboard, scheduler controls, settings, and audit history.
- Optional Telegram notifications and Termux background-service scripts.
- Automated tests cover API security, risk controls, trading workflows, and failure handling.

## Requirements

This project targets Termux on Android. Install Python, NumPy, pandas, Termux:API, and (optionally) `termux-services` using the Termux package manager. NumPy and pandas should come from Termux packages; the virtual environment uses system site packages.

## Setup

```sh
cp .env.example .env
```

Add credentials to the **local** `.env` file only. The template has no credentials. Start in observation mode and use a Capital.com demo account for integration testing. The app's dashboard is intended to bind to loopback on `127.0.0.1:8765`.

```sh
chmod +x start.sh
./start.sh
```

Optional Termux background service:

```sh
bash scripts/setup_service.sh
```

## Configuration

Set the OpenAI-compatible endpoint, model, and API key in `.env`. Capital.com API credentials are also read from `.env`. `BOT_MODE` supports `observe`, `demo`, and `live`; observation mode does not submit orders. Keep credentials and runtime configuration private and never commit `.env`.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The automated tests use mocked dependencies and do not require a broker account. Any live external integration requires separate, deliberate testing with appropriate credentials and account selection.

## Security and status

The dashboard and control API are designed for local use. Runtime databases, account snapshots, logs, settings, and audit records are excluded from this repository. The system can submit broker orders in configured trading modes, so inspect the code and use observation/demo mode while evaluating it. Trading can result in financial loss; this project is not investment advice or a profitability claim.
