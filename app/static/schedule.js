(() => {
  const clinic = document.getElementById("clinic_id");
  const doctor = document.getElementById("doctor_id");
  if (!clinic || !doctor) {
    return;
  }

  const placeholder = doctor.querySelector("option:not([data-clinic-id])");
  const doctors = Array.from(doctor.querySelectorAll("option[data-clinic-id]")).map((option) => ({
    value: option.value,
    label: option.textContent,
    clinicId: option.dataset.clinicId,
  }));

  const renderDoctors = () => {
    const clinicId = clinic.value;
    const clinicLabel = clinic.options[clinic.selectedIndex]?.textContent ?? "";
    const previous = doctor.value;
    doctor.replaceChildren();
    if (placeholder) {
      doctor.append(placeholder);
    }

    const group = document.createElement("optgroup");
    group.label = clinicLabel;
    for (const item of doctors) {
      if (item.clinicId !== clinicId) {
        continue;
      }
      const option = document.createElement("option");
      option.value = item.value;
      option.textContent = item.label;
      if (item.value === previous) {
        option.selected = true;
      }
      group.append(option);
    }
    if (group.children.length > 0) {
      doctor.append(group);
    }
    if (!Array.from(doctor.options).some((option) => option.selected && option.value)) {
      doctor.value = "";
    }
  };

  clinic.addEventListener("change", renderDoctors);
  renderDoctors();
})();
