import os
import requests
import firebase_admin
import hmac
import mercadopago
from zoneinfo import ZoneInfo
from firebase_admin import credentials, firestore
from flask import Flask, jsonify, request
from dotenv import load_dotenv
from flask_cors import CORS
from datetime import datetime

load_dotenv()

app = Flask(__name__)
CORS(app)

                      
caminho_chave = os.getenv("FIREBASE_CREDENTIALS")

credencial = credentials.Certificate(caminho_chave)

firebase_admin.initialize_app(credencial)

db = firestore.client()

                                               
def avisar_telegram(reserva, evento):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        app.logger.warning("Telegram não configurado")
        return False
    mensagem = (
        f"SmartPark - {evento}\n"
        f"Estacionamento: {reserva.get('estacionamento', '')}\n"
        f"Data: {reserva.get('data', '')}\n"
        f"Entrada: {reserva.get('chegada', '')}\n"
        f"Saída: {reserva.get('saida', '')}"
    )
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": mensagem}, timeout=10
        )
        return r.ok and r.json().get("ok", False)
    except requests.RequestException:
        app.logger.warning("Falha no envio Telegram")
        return False

@app.route("/api/telegram/lembretes", methods=["POST"])
def lembretes_telegram():
    segredo = os.getenv("CRON_SECRET", "")
    recebido = request.headers.get("Authorization", "")
    if not segredo or not hmac.compare_digest(recebido, "Bearer " + segredo):
        return jsonify({"erro": "Não autorizado"}), 401
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    enviados = 0
    for doc in db.collection("reservas").where("statusPagamento", "==", "approved").stream():
        reserva = doc.to_dict()
        for campo, hora, evento, registro in [
            ("chegada", "chegada", "Entrada próxima", "entradaRegistrada"),
            ("saida", "saida", "Saída próxima", "saidaRegistrada")
        ]:
            if reserva.get(registro):
                continue
            try:
                horario = datetime.strptime(
                    f"{reserva['data']} {reserva[hora]}", "%Y-%m-%d %H:%M"
                ).replace(tzinfo=ZoneInfo("America/Sao_Paulo"))
            except (ValueError, KeyError, TypeError):
                continue
            minutos = (horario - agora).total_seconds() / 60
            flag = "telegram_" + campo
            if 0 < minutos <= 15 and not reserva.get(flag):
                if avisar_telegram(reserva, evento):
                    doc.reference.update({flag: True})
                    enviados += 1
    return jsonify({"enviados": enviados})

@app.route("/", methods=["GET"])
def inicio():
    return jsonify({
        "mensagem": "Backend do SmartPark funcionando!"
    })


                        
@app.route("/api/estacionamentos", methods=["GET"])
def listar_estacionamentos():

    consulta = db.collection("estacionamentos").stream()

    estacionamentos = []

    for documento in consulta:
        dados = documento.to_dict()
        dados["id"] = documento.id
        estacionamentos.append(dados)

    return jsonify(estacionamentos)


               
@app.route("/api/reservas", methods=["POST"])
def criar_reserva():

    dados = request.get_json(silent=True) or {}

    estacionamento_id = dados.get("estacionamentoId")
    data = dados.get("data")
    chegada = dados.get("chegada")
    saida = dados.get("saida")

                                 
    if not all([estacionamento_id, data, chegada, saida]):
        return jsonify({
            "erro": "Preencha todos os campos da reserva."
        }), 400

                  
    try:
        datetime.strptime(data, "%Y-%m-%d")
    except ValueError:
        return jsonify({
            "erro": "Data inválida."
        }), 400

                      
    formato_hora = "%H:%M"

    try:
        inicio = datetime.strptime(chegada, formato_hora)
        fim = datetime.strptime(saida, formato_hora)
    except ValueError:
        return jsonify({
            "erro": "Horários inválidos."
        }), 400

    if fim <= inicio:
        return jsonify({
            "erro": "A saída deve ser posterior à chegada."
        }), 400

                             
    estacionamento_ref = db.collection(
        "estacionamentos"
    ).document(estacionamento_id)

    reserva_ref = db.collection("reservas").document()

    transaction = db.transaction()

    @firestore.transactional
    def salvar_reserva(transaction):

                                  
        estacionamento_doc = estacionamento_ref.get(
            transaction=transaction
        )

        if not estacionamento_doc.exists:
            raise ValueError("Estacionamento não encontrado.")

        estacionamento = estacionamento_doc.to_dict()

        vagas = int(estacionamento.get("vagasDisponiveis", 0))
        preco_hora = float(estacionamento.get("precoHora", 0))

        if vagas <= 0:
            raise ValueError("Não existem vagas disponíveis.")

                                                          
        consulta = (
            db.collection("reservas")
            .where("estacionamentoId", "==", estacionamento_id)
            .where("data", "==", data)
        )

        reservas_existentes = transaction.get(consulta)

                                        
        for documento in reservas_existentes:

            reserva_existente = documento.to_dict()

            inicio_existente = reserva_existente.get("chegada")
            fim_existente = reserva_existente.get("saida")

            if (
                inicio_existente
                and fim_existente
                and chegada < fim_existente
                and saida > inicio_existente
            ):
                raise ValueError(
                    "Já existe uma reserva neste horário."
                )

                                   
        minutos = (fim - inicio).total_seconds() / 60
        horas = minutos / 60
        valor = round(horas * preco_hora, 2)

                       
        transaction.set(reserva_ref, {
            "estacionamentoId": estacionamento_id,
            "estacionamento": estacionamento.get("nome", ""),
            "data": data,
            "chegada": chegada,
            "saida": saida,
            "inicio": f"{data}T{chegada}:00",
            "fim": f"{data}T{saida}:00",
            "valor": valor,
            "status": "Pendente de pagamento",
            "statusPagamento": "pending"
        })

                                     
        transaction.update(estacionamento_ref, {
            "vagasDisponiveis": vagas - 1
        })

        return {
            "id": reserva_ref.id,
            "valor": valor,
            "vagasDisponiveis": vagas - 1,
            "estacionamento": estacionamento.get("nome", "")
        }

    try:

        resultado = salvar_reserva(transaction)
        avisar_telegram({**resultado, "data": data, "chegada": chegada, "saida": saida}, "Vaga cadastrada")

        return jsonify({
            "mensagem": "Reserva criada com sucesso!",
            "reserva": resultado
        }), 201

    except ValueError as erro:

        return jsonify({
            "erro": str(erro)
        }), 400

    except Exception as erro:

        app.logger.exception("Erro ao criar reserva")

        return jsonify({
            "erro": "Não foi possível criar a reserva."
        }), 500

                                            
                                
                                            

@app.route("/api/pagamentos/criar", methods=["POST"])
def criar_pagamento():

    dados = request.get_json(silent=True) or {}
    reserva_id = dados.get("reservaId")

    if not reserva_id:
        return jsonify({
            "erro": "ID da reserva não informado."
        }), 400

    access_token = os.getenv("MP_ACCESS_TOKEN")

    if not access_token:
        return jsonify({
            "erro": "Mercado Pago não configurado no servidor."
        }), 503

    try:
        reserva_ref = db.collection("reservas").document(reserva_id)
        reserva_doc = reserva_ref.get()

        if not reserva_doc.exists:
            return jsonify({
                "erro": "Reserva não encontrada."
            }), 404

        reserva = reserva_doc.to_dict()

        if reserva.get("statusPagamento") == "approved":
            return jsonify({
                "erro": "Esta reserva já está paga."
            }), 409

        valor = float(reserva.get("valor", 0))

        if valor <= 0:
            return jsonify({
                "erro": "Valor da reserva inválido."
            }), 400

        sdk = mercadopago.SDK(access_token)

        preferencia = {
            "items": [
                {
                    "title": (
                        "Reserva - " +
                        reserva.get("estacionamento", "SmartPark")
                    ),
                    "quantity": 1,
                    "unit_price": valor,
                    "currency_id": "BRL"
                }
            ],
            "external_reference": reserva_id,
            "notification_url": "https://smartpark-backend-2t4g.onrender.com/api/pagamentos/webhook",
            "back_urls": {
                "success": "https://raidouglas.github.io/f-sdePio/?pagamento=sucesso",
                "failure": "https://raidouglas.github.io/f-sdePio/?pagamento=falha",
                "pending": "https://raidouglas.github.io/f-sdePio/?pagamento=pendente"
            },
            "auto_return": "approved"
        }

        resposta_mp = sdk.preference().create(preferencia)

        if resposta_mp.get("status") not in [200, 201]:
            app.logger.error(
                "Erro ao criar preferência: %s",
                resposta_mp
            )

            return jsonify({
                "erro": "Não foi possível criar o pagamento."
            }), 502

        resultado = resposta_mp.get("response", {})

        link_pagamento = resultado.get("sandbox_init_point")

        if not link_pagamento:
            app.logger.error(
                "Link de teste não recebido. Campos retornados: %s",
                list(resultado.keys())
            )

            return jsonify({
                "erro": "Link de pagamento de teste não recebido."
            }), 502

        reserva_ref.update({
            "preferenciaPagamentoId": resultado.get("id")
        })

        return jsonify({
            "mensagem": "Pagamento criado com sucesso!",
            "checkout_url": link_pagamento
        }), 200

    except Exception:
        app.logger.exception("Erro ao criar pagamento")

        return jsonify({
            "erro": "Erro interno ao criar pagamento."
        }), 500

                                            
                                            
                                            

@app.route("/api/pagamentos/webhook", methods=["POST"])
def webhook_pagamento():

    access_token = os.getenv("MP_ACCESS_TOKEN")

    if not access_token:
        return jsonify({"erro": "Mercado Pago não configurado."}), 503

    dados = request.get_json(silent=True) or {}

    pagamento_id = (
        dados.get("data", {}).get("id")
        or request.args.get("data.id")
        or request.args.get("id")
    )

    if not pagamento_id:
        return jsonify({"mensagem": "Notificação recebida."}), 200

    try:
        sdk = mercadopago.SDK(access_token)
        resposta = sdk.payment().get(str(pagamento_id))

        if resposta.get("status") != 200:
            app.logger.warning(
                "Pagamento %s não encontrado ou indisponível. Resposta: %s",
                pagamento_id,
                resposta
            )
            return jsonify({
                "mensagem": "Pagamento ainda não localizado."
            }), 200

        pagamento = resposta.get("response", {})

        if pagamento.get("status") != "approved":
            return jsonify({"mensagem": "Pagamento ainda não aprovado."}), 200

        reserva_id = pagamento.get("external_reference")

        if not reserva_id:
            return jsonify({"erro": "Reserva não identificada."}), 400

        reserva_ref = db.collection("reservas").document(reserva_id)
        reserva_doc = reserva_ref.get()

        if not reserva_doc.exists:
            return jsonify({"erro": "Reserva não encontrada."}), 404

        reserva = reserva_doc.to_dict()

        valor_pago = round(float(pagamento.get("transaction_amount", 0)), 2)
        valor_reserva = round(float(reserva.get("valor", 0)), 2)

        if (
            pagamento.get("currency_id") != "BRL"
            or valor_pago != valor_reserva
        ):
            return jsonify({"erro": "Valor ou moeda do pagamento inválido."}), 400

        if reserva.get("statusPagamento") != "approved":
            avisar_telegram(reserva, "Pagamento realizado")

        reserva_ref.update({
            "statusPagamento": "approved",
            "status": "Confirmada",
            "pagamentoId": str(pagamento_id)
        })

        return jsonify({
            "mensagem": "Pagamento confirmado com sucesso!"
        }), 200

    except Exception:
        app.logger.exception("Erro no webhook do Mercado Pago")
        return jsonify({"erro": "Erro ao confirmar pagamento."}), 500


                                            
                       
                                            

def validar_dispositivo():
    segredo_servidor = os.getenv("DEVICE_SECRET")
    segredo_recebido = request.headers.get("X-Device-Secret", "")

    if not segredo_servidor:
        return False

    return hmac.compare_digest(segredo_servidor, segredo_recebido)

                                            
                                
                                            

@app.route("/api/iot/access-request", methods=["POST"])
def solicitar_acesso():

    if not validar_dispositivo():
        return jsonify({
            "authorized": False,
            "reason": "Dispositivo não autenticado."
        }), 401

    dados = request.get_json(silent=True) or {}

    device_id = dados.get("device_id")
    estacionamento_id = dados.get("parking_lot_id")
    reserva_id = dados.get("reservation_id")
    tipo = dados.get("type")

    if not all([device_id, estacionamento_id, reserva_id, tipo]):
        return jsonify({
            "authorized": False,
            "reason": "Dados incompletos."
        }), 400

    if tipo not in ["ENTRY", "EXIT"]:
        return jsonify({
            "authorized": False,
            "reason": "Tipo de acesso inválido."
        }), 400

    if request.headers.get("X-Device-Id") != device_id:
        return jsonify({
            "authorized": False,
            "reason": "Identificação do dispositivo inválida."
        }), 401

    try:
        reserva_ref = db.collection("reservas").document(reserva_id)
        reserva_doc = reserva_ref.get()

        if not reserva_doc.exists:
            return jsonify({
                "authorized": False,
                "reason": "Reserva não encontrada."
            }), 404

        reserva = reserva_doc.to_dict()

        if reserva.get("estacionamentoId") != estacionamento_id:
            return jsonify({
                "authorized": False,
                "reason": "Reserva pertence a outro estacionamento."
            }), 403

        agora = datetime.now(ZoneInfo("America/Sao_Paulo"))

                                                   
                                           
        
        if tipo == "EXIT":

            estacionamento_ref = db.collection(
                "estacionamentos"
            ).document(estacionamento_id)

            transaction = db.transaction()

            @firestore.transactional
            def registrar_saida(transaction):

                                                       
                reserva_atual_doc = reserva_ref.get(
                    transaction=transaction
                )

                estacionamento_doc = estacionamento_ref.get(
                    transaction=transaction
                )

                if not reserva_atual_doc.exists:
                    return {
                        "erro": "Reserva não encontrada.",
                        "codigo": 404
                    }

                if not estacionamento_doc.exists:
                    return {
                        "erro": "Estacionamento não encontrado.",
                        "codigo": 404
                    }

                reserva_atual = reserva_atual_doc.to_dict()

                if not reserva_atual.get("entradaRegistrada"):
                    return {
                        "erro": "Entrada não registrada para esta reserva.",
                        "codigo": 403
                    }

                if reserva_atual.get("saidaRegistrada"):
                    return {
                        "erro": "Saída já registrada.",
                        "codigo": 409
                    }

                estacionamento = estacionamento_doc.to_dict()

                vagas = int(
                    estacionamento.get("vagasDisponiveis", 0)
                )

                total = int(
                    estacionamento.get("vagasTotais", vagas)
                )

                novas_vagas = min(vagas + 1, total)

                                   
                transaction.update(reserva_ref, {
                    "saidaRegistrada": True,
                    "saidaEm": agora
                })

                                 
                transaction.update(estacionamento_ref, {
                    "vagasDisponiveis": novas_vagas
                })

                return {
                    "vagasDisponiveis": novas_vagas
                }

            resultado = registrar_saida(transaction)

            if "erro" in resultado:
                return jsonify({
                    "authorized": False,
                    "reason": resultado["erro"]
                }), resultado["codigo"]

            return jsonify({
                "authorized": True,
                "reason": "Saída autorizada.",
                "vagasDisponiveis": resultado["vagasDisponiveis"]
            }), 200

                                            
        if reserva.get("statusPagamento") != "approved":
            return jsonify({
                "authorized": False,
                "reason": "Pagamento ainda não aprovado."
            }), 403

        if reserva.get("entradaRegistrada"):
            return jsonify({
                "authorized": False,
                "reason": "Entrada já registrada."
            }), 409

                                             
        data = reserva.get("data")
        chegada = reserva.get("chegada")
        saida = reserva.get("saida")

        try:
            inicio = datetime.strptime(
                f"{data} {chegada}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=ZoneInfo("America/Sao_Paulo"))

            fim = datetime.strptime(
                f"{data} {saida}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=ZoneInfo("America/Sao_Paulo"))

        except (ValueError, TypeError):
            return jsonify({
                "authorized": False,
                "reason": "Data ou horário da reserva inválido."
            }), 400

        if agora < inicio or agora > fim:
            return jsonify({
                "authorized": False,
                "reason": "Fora do horário reservado."
            }), 403

        reserva_ref.update({
            "entradaRegistrada": True,
            "entradaEm": agora
        })

        return jsonify({
            "authorized": True,
            "reason": "Entrada autorizada."
        }), 200

    except Exception:
        app.logger.exception("Erro ao validar acesso")

        return jsonify({
            "authorized": False,
            "reason": "Erro interno ao validar acesso."
        }), 500


@app.route("/api/iot/reserva-ativa", methods=["GET"])
def obter_reserva_ativa():

    if not validar_dispositivo():
        return jsonify({
            "authorized": False,
            "reason": "Dispositivo não autenticado."
        }), 401

    estacionamento_id = request.args.get("parking_lot_id")

    if estacionamento_id != "89vAPnNFZ95HFsWAr3h9":
        return jsonify({
            "authorized": False,
            "reason": "Estacionamento inválido."
        }), 403

    try:
        agora = datetime.now(ZoneInfo("America/Sao_Paulo"))

        reservas = db.collection("reservas").where(
            "estacionamentoId", "==", estacionamento_id
        ).where(
            "statusPagamento", "==", "approved"
        ).stream()

        candidatas = []

        for documento in reservas:
            reserva = documento.to_dict()

            if reserva.get("saidaRegistrada", False):
                continue

                                                          
                                   
            if reserva.get("entradaRegistrada", False):
                candidatas.append(documento.id)
                continue

                                                                
            try:
                inicio = datetime.strptime(
                    f"{reserva.get('data')} {reserva.get('chegada')}",
                    "%Y-%m-%d %H:%M"
                ).replace(tzinfo=ZoneInfo("America/Sao_Paulo"))

                fim = datetime.strptime(
                    f"{reserva.get('data')} {reserva.get('saida')}",
                    "%Y-%m-%d %H:%M"
                ).replace(tzinfo=ZoneInfo("America/Sao_Paulo"))

            except (ValueError, TypeError):
                continue

            if inicio <= agora <= fim:
                candidatas.append(documento.id)

        if len(candidatas) == 0:
            return jsonify({
                "authorized": False,
                "reason": "Nenhuma reserva paga disponível."
            }), 404

        if len(candidatas) > 1:
            return jsonify({
                "authorized": False,
                "reason": "Mais de uma reserva disponível. Identificação ambígua."
            }), 409

        reserva_id = candidatas[0]

        return jsonify({
            "authorized": True,
            "reservation_id": reserva_id,
            "reason": "Reserva localizada."
        }), 200

    except Exception:
        app.logger.exception("Erro ao localizar reserva ativa")

        return jsonify({
            "authorized": False,
            "reason": "Erro interno ao localizar reserva."
        }), 500

                                            
                             
                                            

@app.route("/api/iot/telemetry", methods=["POST"])
def receber_telemetria():

    if not validar_dispositivo():
        return jsonify({
            "erro": "Dispositivo não autenticado."
        }), 401

    dados = request.get_json(silent=True) or {}

    device_id = dados.get("device_id")

    if not device_id:
        return jsonify({
            "erro": "Identificação do dispositivo não informada."
        }), 400

    if request.headers.get("X-Device-Id") != device_id:
        return jsonify({
            "erro": "Identificação do dispositivo inválida."
        }), 401

    dados["atualizadoEm"] = datetime.now(
        ZoneInfo("America/Sao_Paulo")
    )

    db.collection("dispositivos").document(device_id).set(
        dados,
        merge=True
    )

    return jsonify({
        "mensagem": "Telemetria recebida com sucesso!"
    }), 200


if __name__ == "__main__":
    app.run(debug=True, port=5000)
