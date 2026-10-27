import subprocess


def reset_db(name):
    subprocess.run(f"dropdb {name} && createdb {name}", shell=True, check=True)
