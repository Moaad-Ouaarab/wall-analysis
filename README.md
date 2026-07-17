# OptionCharts Watchers

A collection of scripts to automate downloading data from OptionCharts and performing wall analysis.

## Project Structure

- `optioncharts_downloader.py`: Automates logging into OptionCharts and downloading various CSV reports (trending options, high IV, unusual activity, etc.).
- `wall_analysis.py`: Analyzes the downloaded options data to compute "wall" levels and scores for tickers.
- `market_cap_downloader.py`: (Optional) Script for downloading market capitalization data.

## Setup

1. **Clone the repository** (or download the files).
2. **Create a virtual environment** (recommended):
   ```bash
   python -m venv venv
   # On Windows:
   venv\Scripts\activate
   # On macOS/Linux:
   source venv/bin/activate
   ```
3. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```
4. **Configure Environment Variables**:
   Copy the `.env.example` file to `.env` and fill in your OptionCharts credentials:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to include your actual login details:
   ```
   OPTIONCHARTS_EMAIL=your_email@example.com
   OPTIONCHARTS_PASSWORD=your_password
   ```

## Usage

1. **Download Data**:
   Run the downloader script to fetch the latest CSV files into the `optioncharts_downloads` directory:
   ```bash
   python optioncharts_downloader.py
   ```
2. **Analyze Data**:
   Run the wall analysis script to generate the Excel report (`wall_analysis_output.xlsx`) and append to the history file (`wall_history.csv`):
   ```bash
   python wall_analysis.py
   ```
