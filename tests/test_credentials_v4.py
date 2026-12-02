"""Credential-only masking of the assistant's view of a bank message (owner decision 2026-12-02)."""
from app.security.credentials import strip_credentials


def test_an_otp_sms_keeps_everything_but_the_code():
    text = "Bancolombia: tu codigo de verificacion es 482915. No lo compartas. Compra por $50.000 el 02/12/2026 en TIENDA UNO."
    assert strip_credentials(text) == "Bancolombia: tu codigo de verificacion es [CODIGO]. No lo compartas. Compra por $50.000 el 02/12/2026 en TIENDA UNO."


def test_a_grouped_code_and_a_temporary_key_are_masked():
    assert strip_credentials("Su codigo de seguridad es 123 456") == "Su codigo de seguridad es [CODIGO]"
    assert strip_credentials("Tu clave temporal es Ab12Cd34, cámbiala al ingresar") == "Tu clave temporal es [CODIGO], cámbiala al ingresar"
    assert strip_credentials("Password: Xy7!kLm2") == "Password: [CODIGO]"


def test_a_full_card_number_keeps_only_its_last_four():
    assert strip_credentials("Compra con tarjeta 4513123456789012 por $85.000") == "Compra con tarjeta [CUENTA-9012] por $85.000"
    assert strip_credentials("Tarjeta 4513 1234 5678 9012 aprobada") == "Tarjeta [CUENTA-9012] aprobada"
    assert strip_credentials("Cuenta 12345678901234 debitada") == "Cuenta [CUENTA-1234] debitada"


def test_names_merchants_amounts_dates_and_short_references_stay():
    text = "Hola Juan Pérez, enviaste $1.234.567 a MARIA GOMEZ en RAPPI el 2 de diciembre de 2026 a las 10:35. Ref 884213, cuenta *1234."
    assert strip_credentials(text) == text


def test_amounts_and_dates_are_never_taken_for_card_numbers():
    text = "Pagaste $1.600.000 y 1.600.000,00 el 02/12/2026, 02-12-2026 y 02.12.2026 a las 10:35 en TIENDA UNO. Saldo $1600000000."
    assert strip_credentials(text) == text


def test_any_run_of_nine_or_more_digits_keeps_only_its_last_four():
    assert strip_credentials("Tel 3001234567, cuenta 123456789 y ref 12345678") == "Tel [CUENTA-4567], cuenta [CUENTA-6789] y ref 12345678"


def test_cvv_labels_hide_their_three_or_four_digit_value():
    for label in ("CVV", "cvc", "CVV2", "CVC2", "CID", "cid", "cód.", "Cód.", "clv", "CLV"):
        assert strip_credentials(f"Compra $50.000 con {label}: 123 en TIENDA UNO") == f"Compra $50.000 con {label}: [CODIGO] en TIENDA UNO", label
    assert strip_credentials("Amex CID 4821 aprobada") == "Amex CID [CODIGO] aprobada"
    assert strip_credentials("Su cvv es 987.") == "Su cvv es [CODIGO]."
    assert strip_credentials("CVV no se comparte, cód. 2026 de aprobación $4.500") == "CVV no se comparte, cód. [CODIGO] de aprobación $4.500"


def test_card_numbers_with_any_separator_keep_their_last_four():
    for sep in (" ", "\u00a0", "\u202f", ".", "-"):
        card = sep.join(("4513", "1234", "5678", "9012"))
        assert strip_credentials(f"Compra con tarjeta {card} por $85.000.") == "Compra con tarjeta [CUENTA-9012] por $85.000.", repr(sep)


def test_amex_layouts_keep_their_last_four():
    for sep in (" ", "\u00a0", "\u202f", ".", "-"):
        assert strip_credentials(f"Tarjeta 3714{sep}496353{sep}98431 aprobada") == "Tarjeta [CUENTA-8431] aprobada", repr(sep)
        assert strip_credentials(f"Tarjeta 3714{sep}496353{sep}9843 aprobada") == "Tarjeta [CUENTA-9843] aprobada", repr(sep)


def test_any_temporary_key_after_a_credential_label_is_masked():
    assert strip_credentials("Tu clave temporal de Bancolombia es Ab12Cd34") == "Tu clave temporal de Bancolombia es [CODIGO]"
    assert strip_credentials("Tu contraseña temporal para tu Sucursal Virtual: Xy7kLm2p") == "Tu contraseña temporal para tu Sucursal Virtual: [CODIGO]"
    assert strip_credentials("Tu token es «Ab12Cd34» y no vence") == "Tu token es «[CODIGO]» y no vence"
    assert strip_credentials('Tu password: "Xy7kLm2p".') == 'Tu password: "[CODIGO]".'
    assert strip_credentials("Hola Juan Pérez, tu clave de acceso es Ab12Cd34. Compraste $50.000 en RAPPI el 02/12/2026.") == (
        "Hola Juan Pérez, tu clave de acceso es [CODIGO]. Compraste $50.000 en RAPPI el 02/12/2026."
    )


def test_a_warning_sentence_does_not_exempt_its_code():
    assert strip_credentials("No compartas este código con nadie: 482913") == "No compartas este código con nadie: [CODIGO]"
    assert strip_credentials("Nunca te pediremos tu clave. Tu código es 482913.") == "Nunca te pediremos tu clave. Tu código es [CODIGO]."


def test_urls_lose_only_their_secret_parts():
    assert strip_credentials("Ingresa a https://www.bancolombia.com/personas/ver/AbC123xyz?id=998877 para ver") == (
        "Ingresa a https://www.bancolombia.com/personas/ver/[CODIGO]?id=[CODIGO] para ver"
    )
    assert strip_credentials("Entra: https://banco.com/r?token=Ab12Cd34Ef&lang=es.") == "Entra: https://banco.com/r?token=[CODIGO]&lang=[CODIGO]."
    plain = "Más en https://www.bancolombia.com/personas/tarjetas, gracias."
    assert strip_credentials(plain) == plain


def test_stripping_is_idempotent_and_none_passes_through():
    samples = (
        "Tu clave temporal es Ab12Cd34 y tu tarjeta 4513123456789012",
        "No compartas este código con nadie: 482913. CVV 123, tarjeta 3714 496353 98431, tel 3001234567",
        "Entra a https://banco.com/r/AbC123xyz?token=Ab12Cd34Ef#paso2 o bit.ly/3xYz9Ab. Contraseña: «Xy7kLm2p»",
    )
    for text in samples:
        once = strip_credentials(text)
        assert strip_credentials(once) == once, text
    assert strip_credentials(None) is None
