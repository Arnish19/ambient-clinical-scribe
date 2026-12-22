import streamlit as st


def render_icd(icd):
    st.subheader("Unverified ICD-10 suggestions")

    if icd is None:
        return

    recommendations = icd.get("recommendations", [])
    if not recommendations:
        st.info("No supported ICD-10 suggestion")
        return

    for item in recommendations:
        st.write(f"{item['code']} - {item['description']}")
