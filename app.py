from dotenv import load_dotenv

load_dotenv()
from flask import Flask, render_template, request, jsonify, send_file
import os
import base64
import json
import pandas as pd
from openai import OpenAI
from werkzeug.utils import secure_filename
import tempfile
import uuid

# -------------------- Flask Setup --------------------

app = Flask(__name__)

# Secret key (DO NOT regenerate on every run)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-key")

app.config["UPLOAD_FOLDER"] = "uploads"
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16MB

os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "pdf"}

# -------------------- Helpers --------------------


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def encode_image(image_path):
    with open(image_path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def extract_graph_data(image_path, api_key, graph_type="auto", x_label="", y_label=""):
    """Extract data from graph using OpenAI Vision"""

    client = OpenAI(
        api_key=api_key,
        base_url="https://openrouter.ai/api/v1",
        default_headers={
            "HTTP-Referer": "http://localhost:5000",  # required by OpenRouter
            "X-Title": "Graph Data Extractor",  # required by OpenRouter
        },
    )
    base64_image = encode_image(image_path)

    prompt = f"""
Extract numerical data points from this graph.

CRITICAL: Extract data points using GRAPH COORDINATES (the actual x,y values on the graph axes), NOT pixel coordinates from the image.
- NEVER use the bottom-left corner, top-left corner, or any image corner as the origin.
- The graph origin (0,0 in graph terms) is where the X-axis and Y-axis intersect, which may be located anywhere in the image.
- Carefully identify the intersection point of the axes - this is the true graph origin (0,0).
- Measure all data point positions RELATIVE TO this graph origin intersection point.
- Use the scale/range shown on the axes to convert visual positions to actual graph values.
- Double-check that your coordinates are based on the graph's coordinate system, not the image's pixel positions.

Graph type: {graph_type if graph_type != "auto" else "Detect automatically"}
X-axis label: {x_label if x_label else "Detect automatically"}
Y-axis label: {y_label if y_label else "Detect automatically"}

Return ONLY valid JSON in this exact format:
{{
  "graph_type": "",
  "x_axis": {{"label": "", "unit": ""}},
  "y_axis": {{"label": "", "unit": ""}},
  "data_points": [
    {{"x": 0, "y": 0, "uncertainty": 0}}
  ],
  "summary": {{
    "total_points": 0,
    "x_range": [0, 0],
    "y_range": [0, 0],
    "confidence": 0.0,
    "notes": []
  }}
}}
"""

    try:
        response = client.chat.completions.create(
            model="openai/gpt-4o-mini",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/png;base64,{base64_image}"
                            },
                        },
                    ],
                }
            ],
            max_tokens=2000,
        )

        raw = response.choices[0].message.content

        if not raw or not raw.strip():
            raise ValueError("Empty response from model")

        # Remove markdown fences if present
        cleaned = raw.strip()

        if cleaned.startswith("```"):
            cleaned = cleaned.split("```")[1].strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()

        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise ValueError(f"Model did not return valid JSON:\n{cleaned}") from e

        if "data_points" not in data:
            data["data_points"] = []

        return {"success": True, "data": data}

    except Exception as e:
        return {"success": False, "error": str(e)}


# -------------------- Routes --------------------


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload():
    try:
        if "file" not in request.files:
            return jsonify({"error": "No file uploaded"}), 400

        file = request.files["file"]

        if file.filename == "":
            return jsonify({"error": "No file selected"}), 400

        if not allowed_file(file.filename):
            return jsonify({"error": "File type not allowed"}), 400

        filename = f"{uuid.uuid4()}_{secure_filename(file.filename)}"
        temp_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
        file.save(temp_path)

        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            return jsonify({"error": "OPENROUTER_API_KEY not set in .env"}), 500

        graph_type = request.form.get("graph_type", "auto")
        x_label = request.form.get("x_label", "")
        y_label = request.form.get("y_label", "")

        result = extract_graph_data(temp_path, api_key, graph_type, x_label, y_label)

        if not result["success"]:
            os.remove(temp_path)
            return jsonify({"error": result["error"]}), 500

        data_points = result["data"].get("data_points", [])

        if data_points:
            df = pd.DataFrame(data_points)

            csv_name = filename.rsplit(".", 1)[0] + "_data.csv"
            excel_name = filename.rsplit(".", 1)[0] + "_data.xlsx"

            csv_path = os.path.join(app.config["UPLOAD_FOLDER"], csv_name)
            excel_path = os.path.join(app.config["UPLOAD_FOLDER"], excel_name)

            df.to_csv(csv_path, index=False)
            df.to_excel(excel_path, index=False)

            result["data"]["downloads"] = {"csv": csv_name, "excel": excel_name}

            result["data"]["image_filename"] = filename

        return jsonify(result["data"])

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/download/<filename>")
def download_file(filename):
    path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    if os.path.exists(path):
        return send_file(path)
    return jsonify({"error": "File not found"}), 404


@app.route("/api/extract", methods=["POST"])
def api_extract():
    try:
        data = request.json

        if not data or "image" not in data:
            return jsonify({"error": "No image provided"}), 400

        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            return jsonify({"error": "OPENROUTER_API_KEY not set in .env"}), 500

        image_bytes = base64.b64decode(
            data["image"].split(",")[1] if "," in data["image"] else data["image"]
        )

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp.write(image_bytes)
            temp_path = tmp.name

        result = extract_graph_data(
            temp_path,
            api_key,
            data.get("graph_type", "auto"),
            data.get("x_label", ""),
            data.get("y_label", ""),
        )

        os.unlink(temp_path)

        if result["success"]:
            return jsonify(result["data"])
        else:
            return jsonify({"error": result["error"]}), 500

    except Exception as e:
        return jsonify({"error": str(e)}), 500


# -------------------- Run --------------------

if __name__ == "__main__":
    app.run(debug=True, port=5000)
