FROM python:3.11-slim

# Set the working directory in the container
WORKDIR /app

# Copy the requirements file into the container
COPY requirements.txt .

# Install any dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the bot's code into the container
COPY . .

# Stop signal for graceful container termination
STOPSIGNAL SIGTERM

# Command to run the bot
CMD ["python", "-u", "bot.py"]
