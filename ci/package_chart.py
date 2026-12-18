"""Package helm/oan-grievance-service with this build's image, promote it to staging and publish it to oan-helm.

Run by the Jenkins stages of every develop and staging build. The steps are oan-helm's scripts/ci/app_chart.py;
this file only holds the constants of this repository and loads that file at OAN_HELM_REF:

    package_chart.py app-version the Frappe/app version declared in Chart.yaml (appVersion)
    package_chart.py version     the chart version, also the image tag: 0.0.1-develop.<BUILD_NUMBER> on develop,
                                 0.0.1-staging.<BUILD_NUMBER> on staging
    package_chart.py package     develop: writes built-chart/oan-grievance-service-<version>.tgz
    package_chart.py promote     staging: the develop chart of this source tree, its image also tagged for staging
    package_chart.py publish     adds built-chart/ to repository/<branch>/ of oan-helm
    package_chart.py gateway-package, gateway-publish   the same for the routes chart apisix/k8s

See the docstring of app_chart.py for the environment each action needs.
"""

import importlib.util
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OAN_HELM = "https://github.com/Centre-for-Open-Societal-Systems/oan-helm.git"
OAN_HELM_REF = "main"

CONFIG = {
	"chart": "oan-grievance-service",
	"source_repository": "Centre-for-Open-Societal-Systems/oan_grievance_service",
	"release_name": "grievance",
	"release_namespace": "grievance",
	"values_overlay": "helm/environments/dev/oan-grievance-service.yaml",
	"image_path": "frappe.image",
	"version": {
		"fixed": "0.0.1",
	},
	"promote": {
		"release_name": "grievance",
		"release_namespace": "grievance",
		"values_overlay": "helm/environments/staging/oan-grievance-service.yaml",
	},
	"gateway": {
		"chart": "oan-grievance-gateway",
		"source": "apisix/k8s",
		"release_name": "grievance-gateway",
		"values_overlay": "helm/environments/dev/oan-grievance-gateway.yaml",
	},
}


def app_version():
	"""The Frappe/app version declared in Chart.yaml (appVersion), used as single source of truth."""
	chart_yaml = ROOT / "helm" / CONFIG["chart"] / "Chart.yaml"
	text = chart_yaml.read_text(encoding="utf-8")
	match = re.search(r"^appVersion:\s*[\"']?([^\"'\s]+)", text, re.M)
	if not match:
		raise ValueError("appVersion not found in %s" % chart_yaml)
	return match.group(1)


def load_app_chart(work):
	"""scripts/ci of oan-helm at OAN_HELM_REF, without its repository/ archives."""
	target = work / "oan-helm"
	for command in (
		["git", "clone", "--quiet", "--filter=blob:none", "--sparse", "--no-checkout", OAN_HELM, str(target)],
		["git", "sparse-checkout", "set", "scripts/ci"],
		["git", "checkout", "--quiet", OAN_HELM_REF],
	):
		subprocess.run(command, cwd=str(target if command[1] != "clone" else ROOT), check=True)
	spec = importlib.util.spec_from_file_location("oan_app_chart", target / "scripts/ci/app_chart.py")
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


if __name__ == "__main__":
	if sys.argv[1:] == ["app-version"]:
		print(app_version())
		sys.exit(0)
	work = Path(tempfile.mkdtemp(prefix="oan-helm-"))
	try:
		sys.exit(load_app_chart(work).main(CONFIG, ROOT))
	finally:
		shutil.rmtree(str(work), ignore_errors=True)
