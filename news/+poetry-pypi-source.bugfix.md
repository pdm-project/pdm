Fix `pdm import` turning PyPI off when a Poetry project lists it as a source, which has a name but no URL. `pdm lock` then failed or did not find the packages of PyPI.
