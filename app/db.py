import json
import re
import sqlite3
from datetime import datetime, timezone

import click
from flask import current_app, g
from werkzeug.security import generate_password_hash


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# Contas de jogadores e Memory Card online - separadas da tabela `users`, que
# é só de administradores. Idempotente: roda no init_db() e no migrate_db().
#  - players.username é o nick do Kaillera e nunca muda depois do cadastro
#    (o Memory Card de cada um é identificado por ele);
#  - player_tokens guarda só o SHA-256 dos tokens (confirmação de e-mail,
#    redefinição de senha e o token de API que o kailleraclient.dll usa);
#  - games é identificado pelo mesmo "CRC32:TAMANHO" (hex) que o anti-desync
#    do retroarch-k3-ffw calcula do conteúdo (.cue/.m3u resolvidos);
#  - cada versão de um cartão aponta para o arquivo pelo SHA-256 do conteúdo
#    (MEMCARDS_DIR/<sha256>.mcd), então versões iguais compartilham o arquivo;
#  - um memcard sem player_id é o "M. Card da ISO": um cartão só do jogo,
#    usado por todos que jogam nesse modo (no máximo um por jogo);
#  - iso_card_locks: a partida que está usando o M. Card da ISO de um jogo
#    (uma por vez - holder = os nicks dela; expira se o DLL parar de renovar);
#  - room_tickets são os "ingressos" de uso único que provam, ao host de uma
#    sala "Só logados", que quem entrou é mesmo o dono da conta.
PLAYERS_DDL = """
CREATE TABLE IF NOT EXISTS players (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    email_verified_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS player_tokens (
    id INTEGER PRIMARY KEY,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('verify', 'reset', 'api')),
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    used_at TEXT,
    last_used_at TEXT
);

CREATE INDEX IF NOT EXISTS player_tokens_player_idx ON player_tokens(player_id, kind);

CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY,
    content_id TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memcards (
    id INTEGER PRIMARY KEY,
    player_id INTEGER REFERENCES players(id) ON DELETE CASCADE,
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
    current_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    iso_slot INTEGER NOT NULL DEFAULT 1,
    UNIQUE (player_id, game_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS memcards_iso_slot_idx ON memcards(game_id, iso_slot) WHERE player_id IS NULL;

CREATE TABLE IF NOT EXISTS memcard_versions (
    id INTEGER PRIMARY KEY,
    memcard_id INTEGER NOT NULL REFERENCES memcards(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('blank', 'upload', 'match', 'restore')),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE (memcard_id, version)
);

CREATE TABLE IF NOT EXISTS room_tickets (
    id INTEGER PRIMARY KEY,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    room TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    verified_by INTEGER REFERENCES players(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS iso_card_locks (
    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
    holder TEXT NOT NULL,
    players TEXT NOT NULL DEFAULT '',
    room_game TEXT NOT NULL DEFAULT '',
    server TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS iso_card_locks_room_game_idx ON iso_card_locks(room_game COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS voice_requests (
    id INTEGER PRIMARY KEY,
    room_key TEXT NOT NULL,
    discord_id TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    UNIQUE (room_key, discord_id)
);

CREATE TABLE IF NOT EXISTS voice_channels (
    id INTEGER PRIMARY KEY,
    room_key TEXT NOT NULL UNIQUE,
    channel_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    member_ids TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_join_at TEXT NOT NULL
);
"""


#  Torneios (/torneios - app/tournaments.py, motor em app/tournament/):
#  - game_titles: os jogos dos torneios (lista fixa em app/tournament/games.py)
#    (não confundir com `games`, que é o conteúdo da ISO do Memory Card);
#  - um torneio é uma sequência de fases (tournament_stages): liga, grupos,
#    fase de liga suíça (Liga dos Campeões) ou mata-mata;
#  - no mata-mata, tournament_ties é o confronto (agrega ida e volta) e aponta
#    para onde vão o vencedor (next_tie_id) e o perdedor (disputa de 3º);
#  - wallet_entries é o livro-caixa do W$ (app/wallet.py), ref_key única.
TOURNAMENTS_DDL = """
CREATE TABLE IF NOT EXISTS game_titles (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    platform TEXT NOT NULL DEFAULT '',
    championship_id INTEGER REFERENCES championships(id) ON DELETE SET NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tournaments (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    game_title_id INTEGER NOT NULL REFERENCES game_titles(id) ON DELETE RESTRICT,
    organizer_id INTEGER NOT NULL REFERENCES players(id) ON DELETE RESTRICT,
    -- 'libertadores': só de bancos antigos - virou a Copa, world_cup (merge_cup_formats).
    format TEXT NOT NULL
        CHECK (format IN ('league', 'league_knockout', 'ucl', 'world_cup', 'dynamic_groups', 'libertadores',
                          'knockout')),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'registration', 'running', 'finished', 'cancelled')),
    max_players INTEGER NOT NULL,
    entry_fee_cents INTEGER NOT NULL DEFAULT 0 CHECK (entry_fee_cents >= 0),
    prize_split TEXT NOT NULL DEFAULT '60,30,10',
    settings_json TEXT NOT NULL DEFAULT '{}',
    rules TEXT NOT NULL DEFAULT '',
    -- free: o jogador digita o time; choose/draw: times da lista tournament_teams; round: sem time
    -- na inscrição - cada um escolhe o time no jogo, a cada partida (o do jogo fica em tournament_matches).
    team_mode TEXT NOT NULL DEFAULT 'free' CHECK (team_mode IN ('free', 'choose', 'draw', 'round')),
    -- Sem uso: seleções aparecem sempre com a bandeira (a opção "escudo da federação" saiu).
    team_display TEXT NOT NULL DEFAULT 'flag' CHECK (team_display IN ('logo', 'flag')),
    -- Datas prováveis de início e fim (AAAA-MM-DD), informadas pelo organizador.
    starts_on TEXT,
    ends_on TEXT,
    started_at TEXT,
    finished_at TEXT,
    -- Último jogo confirmado (aviso ao organizador; encerra sozinho 24 h depois - notify.py).
    all_played_at TEXT,
    -- Imagem do campeonato enviada pelo organizador (arquivo em TOURNAMENT_IMAGES_DIR - app/images.py).
    image TEXT,
    -- A imagem como aparece no link compartilhado (WhatsApp, Telegram...): um JPEG 1200 x 630 montado no
    -- navegador de quem gerencia (static/js/share-image.js), na mesma pasta da imagem.
    share_image TEXT,
    -- Somente para amigos (privado): só o organizador, os amigos dele e os inscritos o veem nas listas e entram
    -- nele; só amigos se inscrevem. Com o link, os outros veem o aviso e a Visão geral (tournaments.show).
    friends_only INTEGER NOT NULL DEFAULT 0,
    -- Somente convidados (sempre junto com friends_only = 1): só quem o organizador convidou
    -- (tournament_invites, da lista de amigos dele) se inscreve e vê o campeonato nas listas
    -- (store.ACCESS_MODES).
    invite_only INTEGER NOT NULL DEFAULT 0,
    -- Premiação para artilheiro e assistência: o W$ dos jogos (vitória/empate/derrota)
    -- não vai para os jogadores; vira o bônus do campeonato (tournament_matches.bonus_cents),
    -- pago no fim ao artilheiro e ao líder de assistências (store.pay_scorer_prize).
    scorer_prize INTEGER NOT NULL DEFAULT 0,
    -- Campeonato de duplas (2 x 2 no RetroArch TIERES com MultiTap): cada inscrição é uma equipe de
    -- dois jogadores (tournament_entries.partner_id); cada um paga a inscrição, o prêmio da colocação
    -- é dividido entre os dois e o W$/XP de cada jogo vai para os dois. Só começa com todas as
    -- equipes completas, e a partida só vale com os dois de cada equipe no lado certo (live.py).
    doubles INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS tournaments_status_idx ON tournaments(status);

-- ISO do campeonato (app/tournament/iso.py): fica em DOWNLOADS_DIR até o
-- archive.org confirmar a cópia (mesmo MD5); daí a local é apagada e o
-- download redireciona para archive_url.
CREATE TABLE IF NOT EXISTS tournament_isos (
    tournament_id INTEGER PRIMARY KEY REFERENCES tournaments(id) ON DELETE CASCADE,
    stored_name TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    md5 TEXT NOT NULL,
    archive_name TEXT NOT NULL,
    archive_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (archive_status IN ('pending', 'uploading', 'verifying', 'done', 'error')),
    archive_url TEXT,
    archive_error TEXT,
    archive_updated_at TEXT,
    local_removed_at TEXT,
    uploaded_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Ajudantes do campeonato (app/tournament/editors.py): amigos que o organizador
-- escolhe para ajudar a editar os dados, a imagem e a ISO. Com ajudantes, uma
-- alteração feita por um responsável (organizador ou ajudante) só entra depois
-- que outro responsável confirma (tournament_changes).
CREATE TABLE IF NOT EXISTS tournament_editors (
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    added_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tournament_id, player_id)
);
CREATE INDEX IF NOT EXISTS tournament_editors_player_idx ON tournament_editors(player_id);

-- Alteração do campeonato esperando a confirmação de outro responsável
-- (app/tournament/changes.py). Uma por campeonato; cada parte é opcional:
--   values_json: o formulário "Dados do campeonato" validado;
--   image_change = 1: a imagem nova (image; NULL = tirar a imagem);
--   stored_name...: a ISO nova, guardada só neste servidor até a confirmação
--   (só então substitui a atual e vai para o archive.org).
CREATE TABLE IF NOT EXISTS tournament_changes (
    id INTEGER PRIMARY KEY,
    tournament_id INTEGER NOT NULL UNIQUE REFERENCES tournaments(id) ON DELETE CASCADE,
    requested_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    values_json TEXT,
    image_change INTEGER NOT NULL DEFAULT 0 CHECK (image_change IN (0, 1)),
    image TEXT,
    stored_name TEXT,
    original_filename TEXT,
    file_size INTEGER,
    md5 TEXT,
    content_id TEXT,
    submitted_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tournament_entries (
    id INTEGER PRIMARY KEY,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE RESTRICT,
    team_name TEXT NOT NULL DEFAULT '',
    team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    fee_ref TEXT,
    final_position INTEGER,
    -- Desistência com o campeonato em andamento (store.withdraw_running): quando, o motivo
    -- (vai por e-mail aos organizadores) e quem ficou com a vaga dele no mata-mata (suplente).
    withdrawn_at TEXT,
    withdraw_reason TEXT NOT NULL DEFAULT '',
    replaced_by_entry_id INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    -- Grupos dinâmicos: o grupo que ele escolheu (índice em group_names do settings_json;
    -- NULL = sem grupo, ainda precisa escolher). Fora desse formato, sempre NULL.
    group_slot INTEGER,
    -- Campeonato de duplas: o 2º jogador da equipe (entra escolhendo a equipe na inscrição), a
    -- inscrição W$ que ele pagou e quando entrou. NULL = equipe ainda com um jogador (ou individual).
    partner_id INTEGER REFERENCES players(id) ON DELETE RESTRICT,
    partner_fee_ref TEXT,
    partner_joined_at TEXT,
    -- Fase em duplas só no mata-mata (settings_json ko_pairs): o 1º e o 2º de cada grupo viram a
    -- dupla do grupo. A inscrição do 2º aponta para a do 1º, que é a da dupla nos confrontos e
    -- jogos do mata-mata (store.advance). NULL fora disso (e antes de o mata-mata ser gerado).
    pair_entry_id INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    UNIQUE (tournament_id, player_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS tournament_entries_partner_idx ON tournament_entries(tournament_id, partner_id)
    WHERE partner_id IS NOT NULL;

-- Um time por jogador e nenhum time repetido no mesmo campeonato.
CREATE UNIQUE INDEX IF NOT EXISTS tournament_entries_team_idx ON tournament_entries(tournament_id, team_id)
    WHERE team_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS tournament_entries_team_name_idx
    ON tournament_entries(tournament_id, team_name COLLATE NOCASE) WHERE team_name != '';

CREATE TABLE IF NOT EXISTS teams (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'club' CHECK (kind IN ('club', 'national', 'custom')),
    country TEXT NOT NULL DEFAULT '',
    logo TEXT,
    flag TEXT,
    source_key TEXT UNIQUE,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    -- Quem cadastrou (time do jogador, criado no convite de amistoso); NULL = base/admin.
    created_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS team_groups (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS team_group_members (
    group_id INTEGER NOT NULL REFERENCES team_groups(id) ON DELETE CASCADE,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    PRIMARY KEY (group_id, team_id)
);

CREATE TABLE IF NOT EXISTS tournament_teams (
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    PRIMARY KEY (tournament_id, team_id)
);

CREATE TABLE IF NOT EXISTS tournament_stages (
    id INTEGER PRIMARY KEY,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('league', 'groups', 'swiss', 'knockout')),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done')),
    settings_json TEXT NOT NULL DEFAULT '{}',
    all_played_at TEXT,
    arranging INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (tournament_id, seq)
);

CREATE TABLE IF NOT EXISTS tournament_groups (
    id INTEGER PRIMARY KEY,
    stage_id INTEGER NOT NULL REFERENCES tournament_stages(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tournament_group_members (
    group_id INTEGER NOT NULL REFERENCES tournament_groups(id) ON DELETE CASCADE,
    entry_id INTEGER NOT NULL REFERENCES tournament_entries(id) ON DELETE CASCADE,
    draw_order INTEGER NOT NULL,
    PRIMARY KEY (group_id, entry_id)
);

CREATE TABLE IF NOT EXISTS tournament_ties (
    id INTEGER PRIMARY KEY,
    stage_id INTEGER NOT NULL REFERENCES tournament_stages(id) ON DELETE CASCADE,
    round INTEGER NOT NULL,
    position INTEGER NOT NULL,
    legs INTEGER NOT NULL DEFAULT 1 CHECK (legs IN (1, 2)),
    is_third_place INTEGER NOT NULL DEFAULT 0,
    entry_a INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    entry_b INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    is_bye INTEGER NOT NULL DEFAULT 0,
    winner_entry_id INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    next_tie_id INTEGER REFERENCES tournament_ties(id) ON DELETE SET NULL,
    next_slot TEXT CHECK (next_slot IN ('a', 'b')),
    loser_next_tie_id INTEGER REFERENCES tournament_ties(id) ON DELETE SET NULL,
    loser_next_slot TEXT CHECK (loser_next_slot IN ('a', 'b'))
);

CREATE INDEX IF NOT EXISTS tournament_ties_stage_idx ON tournament_ties(stage_id, round, position);

CREATE TABLE IF NOT EXISTS tournament_matches (
    id INTEGER PRIMARY KEY,
    stage_id INTEGER NOT NULL REFERENCES tournament_stages(id) ON DELETE CASCADE,
    group_id INTEGER REFERENCES tournament_groups(id) ON DELETE CASCADE,
    tie_id INTEGER REFERENCES tournament_ties(id) ON DELETE CASCADE,
    round INTEGER NOT NULL,
    leg INTEGER NOT NULL DEFAULT 1,
    home_entry_id INTEGER NOT NULL REFERENCES tournament_entries(id) ON DELETE CASCADE,
    away_entry_id INTEGER NOT NULL REFERENCES tournament_entries(id) ON DELETE CASCADE,
    home_goals INTEGER,
    away_goals INTEGER,
    home_pens INTEGER,
    away_pens INTEGER,
    -- reported/disputed: confirmação entre os jogadores (fase 2).
    status TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'reported', 'disputed', 'confirmed')),
    result_version INTEGER NOT NULL DEFAULT 0,
    -- Placar reportado por um jogador, esperando o adversário (app/tournament/reports.py).
    reported_by_entry_id INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    reported_at TEXT,
    confirmed_at TEXT,
    live_session_id INTEGER REFERENCES live_sessions(id) ON DELETE SET NULL,
    -- Quem saiu da sessão do Kaillera no meio do jogo (app/live.py): perde o
    -- triplo de XP se o placar lido do jogo for confirmado (xp.QUIT_FACTOR).
    quitter_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    -- WO: a inscrição que perdeu o jogo por desistência (3 x 0 para o adversário -
    -- store.withdraw_running). NULL = placar jogado.
    walkover_entry_id INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    -- 1 = o placar reportado é o de quando a partida foi interrompida no
    -- RetroArch TIERES (live._report_abandoned): sem prazo - vale quando UM
    -- dos jogadores confirma ou o organizador decide; até lá, reconectar ou
    -- jogar de novo o substitui (reports.withdraw_interrupted).
    interrupted INTEGER NOT NULL DEFAULT 0,
    -- Campeonato com Premiação para artilheiro e assistência: o que este jogo pôs
    -- no bônus (store._pay_match) - o W$ de vitória/empate e o débito da derrota.
    bonus_cents INTEGER NOT NULL DEFAULT 0,
    -- Jogo de desempate do confronto de mata-mata empatado (store._sync_deciders,
    -- leg depois dos da ida/volta): 'pk' = só pênaltis (modo Pênaltis do jogo -
    -- não conta como jogo no W$, XP e estatísticas), 'match' = nova partida. NULL = jogo normal.
    decider TEXT,
    -- Campeonato com um time diferente a cada rodada (team_mode 'round'): o time que cada um usou
    -- neste jogo - lido do jogo pelo Ao vivo ou informado no reporte (store.set_match_teams).
    -- '' = ainda sem. Nos outros modos o time é o da inscrição.
    home_team_name TEXT NOT NULL DEFAULT '',
    home_team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    away_team_name TEXT NOT NULL DEFAULT '',
    away_team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    -- Mata-mata com a dupla do grupo (tournament_entries.pair_entry_id): o 2º jogador de cada lado
    -- (o da inscrição que aponta para a do lado). O jogo é 2 x 2 e cada dupla escolhe o time a cada
    -- partida, como no "um time diferente a cada rodada" (store.picks_team). NULL nos outros jogos.
    home_mate_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    away_mate_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS tournament_matches_stage_idx ON tournament_matches(stage_id, round);
CREATE INDEX IF NOT EXISTS tournament_matches_status_idx ON tournament_matches(status, reported_at);

-- Histórico de cada jogo: reporte, confirmação, contestação, decisão do
-- organizador/admin, confirmação automática e placar apagado.
CREATE TABLE IF NOT EXISTS match_reports (
    id INTEGER PRIMARY KEY,
    match_id INTEGER NOT NULL REFERENCES tournament_matches(id) ON DELETE CASCADE,
    action TEXT NOT NULL CHECK (action IN ('report', 'confirm', 'dispute', 'resolve', 'auto_confirm', 'clear')),
    entry_id INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL,
    player_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    home_goals INTEGER,
    away_goals INTEGER,
    home_pens INTEGER,
    away_pens INTEGER,
    comment TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS match_reports_match_idx ON match_reports(match_id, id);
CREATE INDEX IF NOT EXISTS tournament_matches_tie_idx ON tournament_matches(tie_id);

CREATE TABLE IF NOT EXISTS wallet_entries (
    id INTEGER PRIMARY KEY,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    amount_cents INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('bonus_inicial', 'inscricao', 'reembolso', 'premio', 'vitoria', 'empate',
                                       'derrota', 'estorno', 'ajuste_admin', 'recarga_pix', 'temporada_bonus',
                                       'temporada_inscricao', 'temporada_compra', 'temporada_venda', 'temporada_lance',
                                       'temporada_devolucao', 'temporada_renovacao')),
    ref_key TEXT NOT NULL UNIQUE,
    tournament_id INTEGER REFERENCES tournaments(id) ON DELETE SET NULL,
    match_id INTEGER REFERENCES tournament_matches(id) ON DELETE SET NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS wallet_entries_player_idx ON wallet_entries(player_id, id);
CREATE INDEX IF NOT EXISTS wallet_entries_tournament_idx ON wallet_entries(tournament_id, kind);
CREATE INDEX IF NOT EXISTS wallet_entries_match_idx ON wallet_entries(match_id);

-- Amizade: pedido de requester para addressee; aceito vira 'accepted', recusado é apagado.
CREATE TABLE IF NOT EXISTS friendships (
    id INTEGER PRIMARY KEY,
    requester_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    addressee_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted')),
    created_at TEXT NOT NULL,
    responded_at TEXT,
    UNIQUE (requester_id, addressee_id),
    CHECK (requester_id != addressee_id)
);
CREATE INDEX IF NOT EXISTS friendships_addressee_idx ON friendships(addressee_id, status);

-- Convite para um campeonato com inscrições abertas (a inscrição continua sendo feita na página do campeonato).
CREATE TABLE IF NOT EXISTS tournament_invites (
    id INTEGER PRIMARY KEY,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    invited_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'declined')),
    created_at TEXT NOT NULL,
    UNIQUE (tournament_id, player_id)
);
CREATE INDEX IF NOT EXISTS tournament_invites_player_idx ON tournament_invites(player_id, status);

-- Central de mensagens do campeonato (app/tournament/messages.py): o convite para a partida
-- ('invite', com o período opcional) e a confirmação ('accept') entre os dois jogadores de um
-- confronto - a dupla de inscrições (entry_a < entry_b) na fase; vale para todos os jogos
-- ainda sem resultado entre eles nela (ida e volta).
CREATE TABLE IF NOT EXISTS tournament_messages (
    id INTEGER PRIMARY KEY,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    stage_id INTEGER NOT NULL REFERENCES tournament_stages(id) ON DELETE CASCADE,
    entry_a INTEGER NOT NULL REFERENCES tournament_entries(id) ON DELETE CASCADE,
    entry_b INTEGER NOT NULL REFERENCES tournament_entries(id) ON DELETE CASCADE,
    from_entry_id INTEGER NOT NULL REFERENCES tournament_entries(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('invite', 'accept')),
    -- Período proposto (AAAA-MM-DD), opcional; na confirmação, o do convite confirmado.
    date_from TEXT,
    date_to TEXT,
    body TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    CHECK (entry_a < entry_b)
);
CREATE INDEX IF NOT EXISTS tournament_messages_pair_idx
    ON tournament_messages(tournament_id, stage_id, entry_a, entry_b, id);

-- ISOs cadastradas pela administração do WE Camp (app/tournament/iso_catalog.py),
-- para os amistosos: nome, jogo base, imagem opcional (TOURNAMENT_IMAGES_DIR) e o
-- arquivo - uma ISO já enviada num Campeonato (file_id) ou enviada aqui, com o
-- mesmo fluxo do archive.org das ISOs de campeonato (colunas iguais às de tournament_isos).
CREATE TABLE IF NOT EXISTS catalog_isos (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    game_title_id INTEGER NOT NULL REFERENCES game_titles(id) ON DELETE RESTRICT,
    image TEXT,
    -- A imagem como aparece no link compartilhado da página da ISO (JPEG 1200 x 630 montado
    -- no navegador de um responsável - static/js/share-image.js), como a do campeonato.
    share_image TEXT,
    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
    stored_name TEXT,
    original_filename TEXT,
    file_size INTEGER,
    md5 TEXT,
    archive_name TEXT,
    archive_status TEXT,
    archive_url TEXT,
    archive_error TEXT,
    archive_updated_at TEXT,
    local_removed_at TEXT,
    archive_progress INTEGER,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    -- ISO enviada por um jogador ("Não encontrou a ISO?"): fica inativa até a
    -- administração liberar (approved_at), confirmando nome, jogo base e imagem.
    requested_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Ajudantes da ISO (app/tournament/editors.py): amigos que quem enviou escolhe para
-- ajudar a editar o nome, o jogo base, a imagem e o arquivo. Quem enviou e os
-- ajudantes são os responsáveis: a alteração feita por um deles numa ISO já liberada
-- entra assim que outro responsável confirma (ou pela administração / pelo prazo).
CREATE TABLE IF NOT EXISTS catalog_iso_editors (
    catalog_iso_id INTEGER NOT NULL REFERENCES catalog_isos(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    added_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (catalog_iso_id, player_id)
);
CREATE INDEX IF NOT EXISTS catalog_iso_editors_player_idx ON catalog_iso_editors(player_id);

-- Alteração de uma ISO já liberada, pedida por um responsável (iso_catalog.request_edit):
-- nome, jogo base, imagem e, opcionalmente, um arquivo novo (mesmas colunas do archive.org
-- de catalog_isos - vai para lá na hora). Até ser aplicada, os amistosos continuam com a
-- versão atual. Aplica quando outro responsável confirma (confirmed_by) ou a administração
-- aprova (approved_at nos dois casos), ou sozinha depois de 24 h do envio (submitted_at) -
-- sempre só depois de o arquivo novo terminar de ir para o archive.org. Uma por ISO:
-- editar de novo substitui a anterior. image_change = 1: troca a imagem pela de `image`
-- (NULL = tira a imagem).
CREATE TABLE IF NOT EXISTS catalog_iso_revisions (
    id INTEGER PRIMARY KEY,
    catalog_iso_id INTEGER NOT NULL UNIQUE REFERENCES catalog_isos(id) ON DELETE CASCADE,
    requested_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    game_title_id INTEGER NOT NULL REFERENCES game_titles(id) ON DELETE RESTRICT,
    image_change INTEGER NOT NULL DEFAULT 0 CHECK (image_change IN (0, 1)),
    image TEXT,
    confirmed_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    stored_name TEXT,
    original_filename TEXT,
    file_size INTEGER,
    md5 TEXT,
    content_id TEXT,
    archive_name TEXT,
    archive_status TEXT,
    archive_url TEXT,
    archive_error TEXT,
    archive_updated_at TEXT,
    archive_progress INTEGER,
    local_removed_at TEXT,
    approved_at TEXT,
    submitted_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Amistoso entre dois amigos, fora dos campeonatos (app/tournament/friendly.py):
-- invited -> accepted -> reported (placar proposto por um) -> confirmed (o outro aceitou).
-- Placar recusado = suspended, até um dos dois propor um placar que o outro aceite.
-- ranked é decidido na confirmação (proteção contra contas fake): só os que
-- valem entram no Ranking, no V/E/D e no XP; unranked_reason diz por que não.
CREATE TABLE IF NOT EXISTS friendly_matches (
    id INTEGER PRIMARY KEY,
    -- ISO escolhida (opcional): a de um campeonato ou uma do cadastro; o jogo vem dela.
    iso_tournament_id INTEGER REFERENCES tournaments(id) ON DELETE SET NULL,
    iso_catalog_id INTEGER REFERENCES catalog_isos(id) ON DELETE SET NULL,
    game_title_id INTEGER REFERENCES game_titles(id) ON DELETE SET NULL,
    home_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    away_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'invited'
        CHECK (status IN ('invited', 'declined', 'cancelled', 'accepted', 'reported', 'suspended', 'confirmed')),
    message TEXT NOT NULL DEFAULT '',
    home_goals INTEGER,
    away_goals INTEGER,
    reported_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    reported_at TEXT,
    rejected_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    rejected_note TEXT NOT NULL DEFAULT '',
    ranked INTEGER NOT NULL DEFAULT 0,
    unranked_reason TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Placar lido do jogo (Ao vivo, live.report_finished): os dois confirmam
    -- (o primeiro fica em first_confirmed_by) ou ele vale sozinho no prazo.
    game_report INTEGER NOT NULL DEFAULT 0,
    first_confirmed_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    -- Quem saiu da sessão no meio de um jogo (o placar até ali conta): perde
    -- o triplo de XP se o amistoso for confirmado (xp.QUIT_FACTOR).
    quitter_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    -- "Placar agregado" (escolhido no convite): no fim mostra a soma dos gols
    -- dos jogos; sem ele, só os jogadores. O XP é sempre jogo a jogo (friendly_games).
    aggregate INTEGER NOT NULL DEFAULT 0,
    -- "Rankeado" (escolhido no convite, liberado só quando os dois já chegaram
    -- ao Rank E em campeonatos): só com ele o amistoso pode valer para o
    -- Ranking/XP (ranked, decidido na confirmação). Sem ele, conta só no card
    -- "Amistosos" do perfil (stats.py).
    ranked_requested INTEGER NOT NULL DEFAULT 1,
    -- "Transmissão com o YouTube" (só quem convida no Rank E): as partidas ligadas ao
    -- amistoso enquanto ele está aceito vão para o broadcaster (broadcaster.queue_matches).
    youtube INTEGER NOT NULL DEFAULT 0,
    -- O time que cada um vinculou (opcional, Rank E): aparece no card e no Ao vivo.
    home_team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    away_team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    -- "Regra do desempate" (com "Placar agregado"; formats.TIEBREAKS, NULL = sem):
    -- tem que haver um vencedor - a soma empatada pede o jogo de desempate
    -- (live._friendly_plan), e os pênaltis dele ficam em home_pens/away_pens.
    tiebreak INTEGER,
    home_pens INTEGER,
    away_pens INTEGER,
    -- Quantos jogos somam (1 a 5, obrigatório com o placar agregado - NULL nos
    -- de antes): depois deles a soma decide, e empatada vem o desempate.
    games_count INTEGER,
    CHECK (home_id != away_id)
);
CREATE INDEX IF NOT EXISTS friendly_matches_home_idx ON friendly_matches(home_id, status);
CREATE INDEX IF NOT EXISTS friendly_matches_away_idx ON friendly_matches(away_id, status);
CREATE INDEX IF NOT EXISTS friendly_matches_confirmed_idx ON friendly_matches(status, ranked, confirmed_at);

-- Os jogos do amistoso lidos pelo RetroArch TIERES (live._report_friendlies),
-- do ponto de vista do amistoso (mandante x visitante): cada um vale sozinho
-- no Ranking, no V/E/D e no XP (xp.FRIENDLY_RESULTS). number = o nº do jogo
-- na lista de partidas do amistoso (live.friendly_games); quit = 1 no jogo de
-- que o quitter_id do amistoso saiu no meio.
CREATE TABLE IF NOT EXISTS friendly_games (
    friendly_id INTEGER NOT NULL REFERENCES friendly_matches(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    live_match_id INTEGER REFERENCES live_matches(id) ON DELETE SET NULL,
    home_goals INTEGER NOT NULL,
    away_goals INTEGER NOT NULL,
    home_pens INTEGER,
    away_pens INTEGER,
    quit INTEGER NOT NULL DEFAULT 0,
    -- O jogo de desempate do amistoso com regra do desempate: 'pk' (modo
    -- Pênaltis - 0 x 0, fora do XP e do V/E/D) ou 'match'; NULL = jogo normal.
    decider TEXT,
    PRIMARY KEY (friendly_id, number)
);

-- Amistoso sem "Placar agregado": cada jogador confirma cada jogo lido do Ao
-- vivo (friendly.confirm_game) - não há placar para informar. Depois do fim
-- da sessão, com todos os jogos confirmados pelos dois, o amistoso fecha.
CREATE TABLE IF NOT EXISTS friendly_game_confirms (
    friendly_id INTEGER NOT NULL REFERENCES friendly_matches(id) ON DELETE CASCADE,
    live_match_id INTEGER NOT NULL REFERENCES live_matches(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    confirmed_at TEXT NOT NULL,
    PRIMARY KEY (live_match_id, player_id)
);

-- Aviso de campeonato liberado (tournament/announce.py): a janela no site
-- some para o jogador depois do "Entendi".
CREATE TABLE IF NOT EXISTS tournament_notices_seen (
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (player_id, tournament_id)
);
"""


def ensure_player_columns(database):
    """Discord vinculado (app/discord.py) - colunas novas de players."""
    columns = {column["name"] for column in database.execute("PRAGMA table_info(players)")}
    for column in ("discord_id", "discord_name", "discord_linked_at"):
        if column not in columns:
            database.execute(f"ALTER TABLE players ADD COLUMN {column} TEXT")
    database.execute("CREATE UNIQUE INDEX IF NOT EXISTS players_discord_idx ON players(discord_id) "
                     "WHERE discord_id IS NOT NULL")
    # Carteira W$ (app/wallet.py): saldo somado e quando o saldo inicial foi creditado.
    if "wallet_cents" not in columns:
        database.execute("ALTER TABLE players ADD COLUMN wallet_cents INTEGER NOT NULL DEFAULT 0")
    if "wallet_started_at" not in columns:
        database.execute("ALTER TABLE players ADD COLUMN wallet_started_at TEXT")
    # Saldo zerado por um débito por derrota: falta avisar o jogador e a administração
    # (notify.empty_wallets, depois do commit).
    if "wallet_empty_pending" not in columns:
        database.execute("ALTER TABLE players ADD COLUMN wallet_empty_pending INTEGER NOT NULL DEFAULT 0")
    # Foto do perfil (nome do arquivo em AVATARS_DIR - app/images.py).
    if "avatar" not in columns:
        database.execute("ALTER TABLE players ADD COLUMN avatar TEXT")
    # Quando a administração mandou o "Conecte sua Conta WE Camp no Kaillera" por e-mail
    # (admin.player_kaillera_invite); a janela do site volta a aparecer depois dele.
    if "kaillera_invite_at" not in columns:
        database.execute("ALTER TABLE players ADD COLUMN kaillera_invite_at TEXT")


def ensure_live_columns(database):
    """Colunas novas das tabelas do Ao vivo (bancos criados antes delas)."""
    columns = {column["name"] for column in database.execute("PRAGMA table_info(iso_profiles)")}
    if columns and "catalog_iso_id" not in columns:
        database.execute("ALTER TABLE iso_profiles ADD COLUMN catalog_iso_id INTEGER "
                         "REFERENCES catalog_isos(id) ON DELETE SET NULL")
    columns = {column["name"] for column in database.execute("PRAGMA table_info(friendly_matches)")}
    if columns and "game_report" not in columns:
        database.execute("ALTER TABLE friendly_matches ADD COLUMN game_report INTEGER NOT NULL DEFAULT 0")
    if columns and "first_confirmed_by" not in columns:
        database.execute("ALTER TABLE friendly_matches ADD COLUMN first_confirmed_by INTEGER "
                         "REFERENCES players(id) ON DELETE SET NULL")
    if columns and "quitter_id" not in columns:
        database.execute("ALTER TABLE friendly_matches ADD COLUMN quitter_id INTEGER "
                         "REFERENCES players(id) ON DELETE SET NULL")
    if columns and "aggregate" not in columns:
        database.execute("ALTER TABLE friendly_matches ADD COLUMN aggregate INTEGER NOT NULL DEFAULT 0")
        # Os de antes da opção sempre mostraram a soma dos jogos: continuam assim.
        database.execute("UPDATE friendly_matches SET aggregate = 1")
    if columns and "ranked_requested" not in columns:
        database.execute("ALTER TABLE friendly_matches ADD COLUMN ranked_requested INTEGER NOT NULL DEFAULT 1")
        # Os de antes da opção: rankeado = o que já valeu; os em aberto e os que
        # não valeram ficam sem (quem quiser que valha marca no próximo convite).
        database.execute("UPDATE friendly_matches SET ranked_requested = ranked")
    if columns and "youtube" not in columns:
        database.execute("ALTER TABLE friendly_matches ADD COLUMN youtube INTEGER NOT NULL DEFAULT 0")
    for column in ("home_team_id", "away_team_id"):
        if columns and column not in columns:
            database.execute(f"ALTER TABLE friendly_matches ADD COLUMN {column} INTEGER "
                             "REFERENCES teams(id) ON DELETE SET NULL")
    for column in ("tiebreak", "home_pens", "away_pens", "games_count"):
        if columns and column not in columns:
            database.execute(f"ALTER TABLE friendly_matches ADD COLUMN {column} INTEGER")
    columns = {column["name"] for column in database.execute("PRAGMA table_info(friendly_games)")}
    if columns and "decider" not in columns:
        database.execute("ALTER TABLE friendly_games ADD COLUMN decider TEXT")
    columns = {column["name"] for column in database.execute("PRAGMA table_info(tournament_matches)")}
    if columns and "quitter_id" not in columns:
        database.execute("ALTER TABLE tournament_matches ADD COLUMN quitter_id INTEGER "
                         "REFERENCES players(id) ON DELETE SET NULL")
    if columns and "interrupted" not in columns:
        database.execute("ALTER TABLE tournament_matches ADD COLUMN interrupted INTEGER NOT NULL DEFAULT 0")
        # Os placares de partida interrompida ainda esperando confirmação (de antes
        # da regra, com o prazo de 24 h): ficam sem prazo, como os novos.
        database.execute(
            "UPDATE tournament_matches SET interrupted = 1 WHERE status = 'reported' AND reported_by_entry_id IS NULL "
            "AND (SELECT r.comment FROM match_reports r WHERE r.match_id = tournament_matches.id AND r.action = 'report' "
            "ORDER BY r.id DESC LIMIT 1) LIKE 'Partida interrompida no RetroArch TIERES%'")
    columns = {column["name"] for column in database.execute("PRAGMA table_info(live_matches)")}
    if columns and "game_report" not in columns:
        database.execute("ALTER TABLE live_matches ADD COLUMN game_report TEXT")
    if columns and "verified" not in columns:
        # As partidas de antes da regra ficam de fora (mandadas sem login garantido).
        database.execute("ALTER TABLE live_matches ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
    for column, kind in (("reconnecting_at", "TEXT"), ("reconnect_session", "TEXT"), ("resume_key", "TEXT"),
                         ("frame_base", "INTEGER NOT NULL DEFAULT 0"), ("hidden", "INTEGER NOT NULL DEFAULT 0"),
                         ("deleted_at", "TEXT"), ("quit_nick", "TEXT"),
                         ("setup_frame", "INTEGER NOT NULL DEFAULT 0"), ("waiting", "INTEGER NOT NULL DEFAULT 0"),
                         ("whistle_frame", "INTEGER NOT NULL DEFAULT 0")):
        if columns and column not in columns:
            database.execute(f"ALTER TABLE live_matches ADD COLUMN {column} {kind}")
    columns = {column["name"] for column in database.execute("PRAGMA table_info(live_match_reports)")}
    if columns and "context_noticed" not in columns:
        database.execute("ALTER TABLE live_match_reports ADD COLUMN context_noticed INTEGER NOT NULL DEFAULT 0")


def ensure_tournament_columns(database):
    """Colunas novas de tournaments e tournament_stages (bancos criados antes delas)."""
    columns = {column["name"] for column in database.execute("PRAGMA table_info(tournaments)")}
    if not columns:
        return  # banco sem torneios ainda - o TOURNAMENTS_DDL cria a tabela completa
    for column in ("starts_on", "ends_on", "all_played_at", "image", "share_image"):
        if column not in columns:
            database.execute(f"ALTER TABLE tournaments ADD COLUMN {column} TEXT")
    if "friends_only" not in columns:
        database.execute("ALTER TABLE tournaments ADD COLUMN friends_only INTEGER NOT NULL DEFAULT 0")
    if "invite_only" not in columns:
        database.execute("ALTER TABLE tournaments ADD COLUMN invite_only INTEGER NOT NULL DEFAULT 0")
    if "scorer_prize" not in columns:
        database.execute("ALTER TABLE tournaments ADD COLUMN scorer_prize INTEGER NOT NULL DEFAULT 0")
    if "doubles" not in columns:
        database.execute("ALTER TABLE tournaments ADD COLUMN doubles INTEGER NOT NULL DEFAULT 0")
    team_columns = {column["name"] for column in database.execute("PRAGMA table_info(teams)")}
    if team_columns and "created_by" not in team_columns:
        database.execute("ALTER TABLE teams ADD COLUMN created_by INTEGER REFERENCES players(id) ON DELETE SET NULL")
    match_columns = {column["name"] for column in database.execute("PRAGMA table_info(tournament_matches)")}
    if match_columns and "bonus_cents" not in match_columns:
        database.execute("ALTER TABLE tournament_matches ADD COLUMN bonus_cents INTEGER NOT NULL DEFAULT 0")
    if match_columns and "decider" not in match_columns:
        database.execute("ALTER TABLE tournament_matches ADD COLUMN decider TEXT")
    stage_columns = {column["name"] for column in database.execute("PRAGMA table_info(tournament_stages)")}
    if stage_columns and "all_played_at" not in stage_columns:
        database.execute("ALTER TABLE tournament_stages ADD COLUMN all_played_at TEXT")
    # Ordem dinâmica do mata-mata: chaveamento esperando o organizador confirmar (store.arrange_bracket).
    if stage_columns and "arranging" not in stage_columns:
        database.execute("ALTER TABLE tournament_stages ADD COLUMN arranging INTEGER NOT NULL DEFAULT 0")
    # Desistência com o campeonato em andamento e o WO (store.withdraw_running).
    entry_columns = {column["name"] for column in database.execute("PRAGMA table_info(tournament_entries)")}
    for column, kind in (("withdrawn_at", "TEXT"), ("withdraw_reason", "TEXT NOT NULL DEFAULT ''"),
                         ("replaced_by_entry_id", "INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL"),
                         ("group_slot", "INTEGER"),
                         # Campeonato de duplas: o 2º jogador da equipe.
                         ("partner_id", "INTEGER REFERENCES players(id) ON DELETE RESTRICT"),
                         ("partner_fee_ref", "TEXT"), ("partner_joined_at", "TEXT"),
                         # Fase em duplas só no mata-mata: a dupla do grupo (o 2º aponta para o 1º).
                         ("pair_entry_id", "INTEGER REFERENCES tournament_entries(id) ON DELETE SET NULL")):
        if entry_columns and column not in entry_columns:
            database.execute(f"ALTER TABLE tournament_entries ADD COLUMN {column} {kind}")
    match_columns = {column["name"] for column in database.execute("PRAGMA table_info(tournament_matches)")}
    if match_columns and "walkover_entry_id" not in match_columns:
        database.execute("ALTER TABLE tournament_matches ADD COLUMN walkover_entry_id INTEGER "
                         "REFERENCES tournament_entries(id) ON DELETE SET NULL")
    # O time de cada um no jogo (campeonato com um time diferente a cada rodada) e, no mata-mata
    # com a dupla do grupo, o 2º jogador de cada lado.
    for column, kind in (("home_team_name", "TEXT NOT NULL DEFAULT ''"),
                         ("home_team_id", "INTEGER REFERENCES teams(id) ON DELETE SET NULL"),
                         ("away_team_name", "TEXT NOT NULL DEFAULT ''"),
                         ("away_team_id", "INTEGER REFERENCES teams(id) ON DELETE SET NULL"),
                         ("home_mate_id", "INTEGER REFERENCES players(id) ON DELETE SET NULL"),
                         ("away_mate_id", "INTEGER REFERENCES players(id) ON DELETE SET NULL")):
        if match_columns and column not in match_columns:
            database.execute(f"ALTER TABLE tournament_matches ADD COLUMN {column} {kind}")
    # CRC32:TAMANHO do arquivo (o content_id que o RetroArch TIERES manda no placar ao vivo - app/live.py).
    for table in ("tournament_isos", "catalog_isos"):
        table_columns = {column["name"] for column in database.execute(f"PRAGMA table_info({table})")}
        if table_columns and "content_id" not in table_columns:
            database.execute(f"ALTER TABLE {table} ADD COLUMN content_id TEXT")
    # Percentual do envio para o archive.org (barra de progresso - static/js/archive-progress.js).
    for table in ("tournament_isos", "catalog_isos", "files"):
        table_columns = {column["name"] for column in database.execute(f"PRAGMA table_info({table})")}
        if table_columns and "archive_progress" not in table_columns:
            database.execute(f"ALTER TABLE {table} ADD COLUMN archive_progress INTEGER")
    # ISO do campeonato escolhida na lista dos amistosos ("c:<cadastro>" ou "t:<campeonato>" -
    # iso_catalog.chosen_file): o arquivo é o daquela ISO, nunca apagado nem enviado por aqui.
    # Na alteração que espera confirmação (tournament_changes), o mesmo valor em iso_source.
    for table, column in (("tournament_isos", "source"), ("tournament_changes", "iso_source")):
        table_columns = {row["name"] for row in database.execute(f"PRAGMA table_info({table})")}
        if table_columns and column not in table_columns:
            database.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    catalog_columns = {column["name"] for column in database.execute("PRAGMA table_info(catalog_isos)")}
    for column, kind in (("requested_by", "INTEGER REFERENCES players(id) ON DELETE SET NULL"),
                         ("approved_at", "TEXT"), ("share_image", "TEXT")):
        if catalog_columns and column not in catalog_columns:
            database.execute(f"ALTER TABLE catalog_isos ADD COLUMN {column} {kind}")
    # Imagem na alteração pendente da ISO e quem (outro responsável) a confirmou.
    revision_columns = {column["name"] for column in database.execute("PRAGMA table_info(catalog_iso_revisions)")}
    for column, kind in (("image_change", "INTEGER NOT NULL DEFAULT 0"), ("image", "TEXT"),
                         ("confirmed_by", "INTEGER REFERENCES players(id) ON DELETE SET NULL")):
        if revision_columns and column not in revision_columns:
            database.execute(f"ALTER TABLE catalog_iso_revisions ADD COLUMN {column} {kind}")


def _table_ddl(script, table, new_name):
    """O CREATE TABLE de `table` tirado do script do schema, com o nome trocado
    para `new_name` (a tabela refeita nas migrações). A definição termina no ");"
    do começo de uma linha: um ");" no meio de um comentário dela (ex.:
    "(tournament_entries.partner_id);") não corta o CREATE pela metade - o que
    dava "incomplete input" ao refazer a tabela."""
    head = f"CREATE TABLE IF NOT EXISTS {table} ("
    start = script.index(head)
    end = re.compile(r"^\);", re.MULTILINE).search(script, start).end()
    return script[start:end].replace(head, f"CREATE TABLE {new_name} (", 1)


def allow_tournament_formats(database):
    """Bancos de antes dos formatos "Pontos corridos + mata-mata" e "Grupos
    dinâmicos" têm o CHECK de tournaments.format sem eles (e os de antes do "um
    time diferente a cada rodada", o de tournaments.team_mode sem 'round'). Como em allow_iso_memcards,
    a tabela é refeita (mesmos ids e colunas) com a definição atual do
    TOURNAMENTS_DDL; as outras tabelas continuam apontando para ela pelo nome."""
    row = database.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tournaments'").fetchone()
    if row is None or ("dynamic_groups" in row["sql"] and "'draw', 'round'" in row["sql"]):
        return
    ddl = _table_ddl(TOURNAMENTS_DDL, "tournaments", "tournaments_new")
    database.commit()
    database.execute("PRAGMA foreign_keys = OFF")
    try:
        # A tabela nova sozinha primeiro, para saber as colunas em comum (executescript faz COMMIT antes).
        database.executescript("DROP TABLE IF EXISTS tournaments_new;\n" + ddl)
        new_columns = {c["name"] for c in database.execute("PRAGMA table_info(tournaments_new)")}
        columns = ", ".join(c["name"] for c in database.execute("PRAGMA table_info(tournaments)")
                            if c["name"] in new_columns)
        database.executescript(f"""
            BEGIN;
            INSERT INTO tournaments_new ({columns}) SELECT {columns} FROM tournaments;
            DROP TABLE tournaments;
            ALTER TABLE tournaments_new RENAME TO tournaments;
            COMMIT;
        """)
    except Exception:
        database.rollback()  # a tabela antiga fica como estava
        raise
    finally:
        database.execute("PRAGMA foreign_keys = ON")
    broken = database.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        raise RuntimeError(f"tournaments: {len(broken)} referência(s) quebrada(s) depois de refazer a tabela")


def allow_season_wallet(database):
    """Bancos de antes da temporada (app/team_editor) têm o CHECK de wallet_entries.kind sem os
    lançamentos dela: a tabela é refeita com os mesmos ids, como em allow_tournament_formats.
    Nenhuma tabela aponta para wallet_entries."""
    row = database.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'wallet_entries'").fetchone()
    if row is None or "'temporada_renovacao'" in row["sql"]:
        return
    ddl = _table_ddl(TOURNAMENTS_DDL, "wallet_entries", "wallet_entries_new")
    database.commit()
    try:
        database.executescript("DROP TABLE IF EXISTS wallet_entries_new;\n" + ddl)
        columns = ", ".join(c["name"] for c in database.execute("PRAGMA table_info(wallet_entries)"))
        database.executescript(f"""
            BEGIN;
            INSERT INTO wallet_entries_new ({columns}) SELECT {columns} FROM wallet_entries;
            DROP TABLE wallet_entries;
            ALTER TABLE wallet_entries_new RENAME TO wallet_entries;
            CREATE INDEX IF NOT EXISTS wallet_entries_player_idx ON wallet_entries(player_id, id);
            CREATE INDEX IF NOT EXISTS wallet_entries_tournament_idx ON wallet_entries(tournament_id, kind);
            CREATE INDEX IF NOT EXISTS wallet_entries_match_idx ON wallet_entries(match_id);
            COMMIT;
        """)
    except Exception:
        database.rollback()  # a tabela antiga fica como estava
        raise


# A antiga Libertadores (a Copa com ida e volta como padrão), para os campeonatos que eram dela.
LIBERTADORES_DEFAULTS = {"groups": 2, "group_legs": 2, "qualifiers": 2, "ko_legs": 2, "final_legs": 1,
                         "third_place": False}


def merge_cup_formats(database):
    """Copa do Mundo e Libertadores viraram um formato só, "Copa (grupos +
    mata-mata)" (world_cup): a ida e volta nos grupos e no mata-mata já são
    opções dele, e com os grupos em ida e volta o mata-mata sai pela campanha,
    como na Libertadores (store.advance). Os campeonatos Libertadores (e as
    alterações esperando confirmação com ela) passam a world_cup com a
    configuração que tinham. O CHECK de tournaments.format continua aceitando
    'libertadores' (bancos antigos)."""
    def merged(settings):
        return {**LIBERTADORES_DEFAULTS, **(settings or {})}

    def loads(text):
        try:
            return json.loads(text or "{}")
        except ValueError:
            return {}

    for row in database.execute("SELECT id, settings_json FROM tournaments WHERE format = 'libertadores'").fetchall():
        settings = merged(loads(row["settings_json"]))
        database.execute("UPDATE tournaments SET format = 'world_cup', settings_json = ?, updated_at = ? WHERE id = ?",
                         (json.dumps(settings), now(), row["id"]))
    for row in database.execute("SELECT id, values_json FROM tournament_changes "
                                "WHERE values_json LIKE '%libertadores%'").fetchall():
        values = loads(row["values_json"])
        if values.get("format") == "libertadores":
            values["format"], values["config"] = "world_cup", merged(values.get("config"))
            database.execute("UPDATE tournament_changes SET values_json = ? WHERE id = ?", (json.dumps(values), row["id"]))


def allow_iso_memcards(database):
    """Bancos de antes do "M. Card da ISO" têm memcards.player_id NOT NULL.
    O SQLite não muda a restrição de uma coluna, então a tabela é refeita com
    os mesmos ids - memcard_versions continua apontando para ela pelo nome."""
    columns = {column["name"]: column for column in database.execute("PRAGMA table_info(memcards)")}
    if "player_id" not in columns or not columns["player_id"]["notnull"]:
        return
    database.commit()
    database.execute("PRAGMA foreign_keys = OFF")
    try:
        database.executescript("""
            BEGIN;
            CREATE TABLE memcards_new (
                id INTEGER PRIMARY KEY,
                player_id INTEGER REFERENCES players(id) ON DELETE CASCADE,
                game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
                current_version INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (player_id, game_id)
            );
            INSERT INTO memcards_new (id, player_id, game_id, current_version, created_at, updated_at)
                SELECT id, player_id, game_id, current_version, created_at, updated_at FROM memcards;
            DROP TABLE memcards;
            ALTER TABLE memcards_new RENAME TO memcards;
            COMMIT;
        """)
    finally:
        database.execute("PRAGMA foreign_keys = ON")
    broken = database.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        raise RuntimeError(f"memcards: {len(broken)} referência(s) quebrada(s) depois de refazer a tabela")


def add_iso_card_slots(database):
    """O "M. Card da ISO" passou a ter dois cartões por jogo, um para cada
    slot: memcards.iso_slot (1 ou 2; nos cartões dos jogadores é sempre 1 e
    não quer dizer nada). O cartão da ISO que já existia fica no slot 1, e o
    índice único de um cartão da ISO por jogo vira um por jogo e slot."""
    columns = {column["name"] for column in database.execute("PRAGMA table_info(memcards)")}
    if not columns:
        return  # banco sem memory cards ainda - o PLAYERS_DDL cria a tabela já com a coluna
    if "iso_slot" not in columns:
        database.execute("ALTER TABLE memcards ADD COLUMN iso_slot INTEGER NOT NULL DEFAULT 1")
    database.execute("DROP INDEX IF EXISTS memcards_iso_idx")


# Partidas ao vivo (app/live.py): o placar que o RetroArch TIERES lê da RAM do
# Winning Eleven e o kailleraclient.dll manda durante a partida.
#  - live_matches: uma por partida (a chave junta ISO, jogadores e o frame do
#    pontapé inicial, igual em todos os PCs dela);
#  - live_match_reports: o último estado que cada PC mandou;
#  - iso_team_slots: nome/time de cada slot do jogo, por ISO (aprendido dos
#    jogos de campeonato ou cadastrado pelo admin).
LIVE_DDL = """
CREATE TABLE IF NOT EXISTS live_matches (
    id INTEGER PRIMARY KEY,
    match_key TEXT NOT NULL UNIQUE,
    content_id TEXT NOT NULL DEFAULT '',
    room TEXT NOT NULL DEFAULT '',
    players_json TEXT NOT NULL DEFAULT '[]',
    local_players_json TEXT NOT NULL DEFAULT '[]',
    visita_players_json TEXT NOT NULL DEFAULT '[]',
    kickoff_frame INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'live' CHECK (status IN ('live', 'finished', 'abandoned')),
    period INTEGER NOT NULL DEFAULT 0,
    clock_left INTEGER NOT NULL DEFAULT 0,
    half_frames INTEGER NOT NULL DEFAULT 18000,
    local_slot INTEGER,
    visita_slot INTEGER,
    local_goals INTEGER NOT NULL DEFAULT 0,
    visita_goals INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL DEFAULT '{}',
    reporters INTEGER NOT NULL DEFAULT 0,
    -- No fim: 1 = os PCs que mandaram o estado final concordam no placar (2 ou mais).
    agreed INTEGER NOT NULL DEFAULT 0,
    tournament_match_id INTEGER REFERENCES tournament_matches(id) ON DELETE SET NULL,
    friendly_id INTEGER REFERENCES friendly_matches(id) ON DELETE SET NULL,
    is_test INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    -- Jogo de campeonato encerrado: o placar lido virou o reporte do jogo
    -- ('reportado') ou o motivo de não ter virado (live.report_finished).
    game_report TEXT,
    -- 1 = cada jogador mandou o placar do próprio PC, logado na conta dele
    -- (live.refresh); só assim a partida aparece, entra em campeonato e reporta.
    verified INTEGER NOT NULL DEFAULT 0,
    -- Reconectar do Kaillera (live.api_reconnect): a partida interrompida volta
    -- a valer, em primeiro na lista com "Reconectando", desde o replay escolhido
    -- pelo host (reconnect_session = o session_id do Stream ao vivo) até ele
    -- liberar os controles - aí os PCs mandam o placar com resume = a sessão e
    -- ela segue "Ao vivo" (resume_key, a chave deles; frame_base soma aos
    -- quadros novos, que recomeçam do 1, o maior quadro de antes).
    reconnecting_at TEXT,
    reconnect_session TEXT,
    resume_key TEXT,
    frame_base INTEGER NOT NULL DEFAULT 0,
    -- 1 = o administrador ocultou o card (live.hide): some do Ao vivo e do placar
    -- ao vivo da tabela para jogadores e visitantes; o resultado não muda.
    hidden INTEGER NOT NULL DEFAULT 0,
    -- Partida interrompida que todos os jogadores excluíram (live.delete_card,
    -- live_match_deletions): o card sai do site (hidden = 1) e ela não vale
    -- mais (partida livre, placar de quando parou no jogo de campeonato).
    deleted_at TEXT,
    -- Quem saiu da partida pelo menu de pausa do jogo (EXIT MATCH - o fork
    -- manda "quit", o controle de quem abriu a pausa): vale o placar de quando
    -- ele saiu, sem "jogar de novo" nem Reconectar, e ele perde o triplo de XP.
    quit_nick TEXT,
    -- O começo do card (fork novo, "setup"): o quadro da tela de configuração da
    -- partida, do "Repeat" ou do pontapé - a chave dele (match_key) e o ponto de
    -- partida do broadcaster (o state save do host, /spectate/<id>/checkpoint).
    setup_frame INTEGER NOT NULL DEFAULT 0,
    -- Antes do pontapé: 1 = "Aguardando o início da partida", 2 = "Aguardando o
    -- reinício da partida" (saíram com menos de 2 minutos e 0x0 - live.EARLY_FRAMES);
    -- 0 = jogando (ou terminada).
    waiting INTEGER NOT NULL DEFAULT 0,
    -- O quadro do apito inicial (os 2 minutos contam dele); 0 = ainda não.
    whistle_frame INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS live_matches_status_idx ON live_matches(status, updated_at);
CREATE INDEX IF NOT EXISTS live_matches_tournament_match_idx ON live_matches(tournament_match_id);

-- "Excluir" no card de uma partida interrompida (live.delete_card): um pedido
-- por jogador; com todos os jogadores da partida, o card sai do site
-- (live_matches.deleted_at).
CREATE TABLE IF NOT EXISTS live_match_deletions (
    live_match_id INTEGER NOT NULL REFERENCES live_matches(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (live_match_id, player_id)
);

-- Placar final combinado de uma partida livre interrompida (app/tournament/free.py):
-- um dos dois informa (reported), o outro confirma (confirmed) ou não aceita
-- (suspended, com o motivo: qualquer um propõe outro). Só confirmada ela conta
-- no card "Partidas livres" do perfil.
CREATE TABLE IF NOT EXISTS free_match_scores (
    live_match_id INTEGER PRIMARY KEY REFERENCES live_matches(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('reported', 'suspended', 'confirmed')),
    local_goals INTEGER NOT NULL,
    visita_goals INTEGER NOT NULL,
    reported_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    reported_at TEXT NOT NULL,
    rejected_by INTEGER REFERENCES players(id) ON DELETE SET NULL,
    rejected_note TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS free_match_scores_status_idx ON free_match_scores(status, reported_by);

CREATE TABLE IF NOT EXISTS live_match_reports (
    live_match_id INTEGER NOT NULL REFERENCES live_matches(id) ON DELETE CASCADE,
    reporter TEXT NOT NULL COLLATE NOCASE,
    player_id INTEGER REFERENCES players(id) ON DELETE SET NULL,
    frame INTEGER NOT NULL DEFAULT 0,
    final INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- 1 = este PC já recebeu o aviso "Partida valida pelo campeonato/amistoso"
    -- (live.context_screen_notice): uma vez por PC e por partida.
    context_noticed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (live_match_id, reporter)
);

CREATE TABLE IF NOT EXISTS iso_team_slots (
    content_id TEXT NOT NULL,
    slot INTEGER NOT NULL,
    ram_name TEXT NOT NULL DEFAULT '',
    room TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    source TEXT NOT NULL DEFAULT '' CHECK (source IN ('', 'aprendido', 'admin')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (content_id, slot)
);

-- Jogo base e campeonato de cada ISO (logos dos cards): aprendido do jogo de
-- campeonato ligado à partida, achado pelo nome do arquivo ou do admin.
CREATE TABLE IF NOT EXISTS iso_profiles (
    content_id TEXT PRIMARY KEY,
    game_title_id INTEGER REFERENCES game_titles(id) ON DELETE SET NULL,
    tournament_id INTEGER REFERENCES tournaments(id) ON DELETE SET NULL,
    catalog_iso_id INTEGER REFERENCES catalog_isos(id) ON DELETE SET NULL,
    source TEXT NOT NULL DEFAULT '' CHECK (source IN ('', 'aprendido', 'admin')),
    updated_at TEXT NOT NULL
);
"""


# Transmissão das partidas no YouTube (app/broadcaster.py):
#  - broadcast_agents: os PCs broadcaster (o token deles, só o hash; o que
#    contaram na última consulta);
#  - broadcasts: uma por card do Ao vivo - na fila, dada a um broadcaster,
#    ao vivo, encerrada, falhou ou cancelada - com a sessão do Stream ao vivo
#    que ele assiste, de que quadro a que quadro, e a live no YouTube.
BROADCAST_DDL = """
CREATE TABLE IF NOT EXISTS broadcast_agents (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    token_hash TEXT NOT NULL,
    slots INTEGER NOT NULL DEFAULT 1,
    version TEXT NOT NULL DEFAULT '',
    status_json TEXT NOT NULL DEFAULT '{}',
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    -- Ligar e desligar sozinho (broadcaster.wake_for_queue / _shutdown_due): 1 = o site
    -- manda desligar depois de idle_minutes sem nada para transmitir e liga de novo
    -- com o pacote mágico (Wake on LAN: o MAC do PC, o endereço e a porta UDP do roteador).
    power_auto INTEGER NOT NULL DEFAULT 0,
    idle_minutes INTEGER NOT NULL DEFAULT 60,
    wol_mac TEXT NOT NULL DEFAULT '',
    wol_host TEXT NOT NULL DEFAULT '',
    wol_port INTEGER NOT NULL DEFAULT 9,
    idle_since TEXT,   -- ligado e sem nada para fazer desde
    shutdown_at TEXT,  -- o site mandou desligar (NULL depois que ele volta a consultar)
    wake_sent_at TEXT  -- o último pacote mágico
);

CREATE TABLE IF NOT EXISTS broadcasts (
    id INTEGER PRIMARY KEY,
    live_match_id INTEGER NOT NULL UNIQUE REFERENCES live_matches(id) ON DELETE CASCADE,
    reason TEXT NOT NULL CHECK (reason IN ('campeonato', 'admin', 'amistoso')),
    -- 1 = reprise: a partida já encerrada, do replay do Stream ao vivo (o administrador
    -- pediu "Transmitir" num card encerrado).
    replay INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'assigned', 'live', 'done', 'failed', 'cancelled')),
    agent_id INTEGER REFERENCES broadcast_agents(id) ON DELETE SET NULL,
    session_id TEXT,
    start_frame INTEGER,
    stop_frame INTEGER,
    youtube_id TEXT,
    youtube_url TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    assigned_at TEXT,
    started_at TEXT,
    ended_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS broadcasts_status_idx ON broadcasts(status, agent_id);

-- Melhores momentos (app/broadcaster.py, 2026-12-21): os gols da partida num vídeo vertical
-- que o agente do broadcaster monta da transmissão e envia; fica HIGHLIGHT_KEEP (48 h) em
-- HIGHLIGHTS_DIR, para o administrador baixar ou enviar ao TikTok / Instagram pelo card.
-- Um por partida: o envio seguinte (a reprise, a parte depois de um Reconectar) substitui.
-- stored_name vazio = não veio vídeo (error diz por quê).
CREATE TABLE IF NOT EXISTS broadcast_highlights (
    id INTEGER PRIMARY KEY,
    live_match_id INTEGER NOT NULL UNIQUE REFERENCES live_matches(id) ON DELETE CASCADE,
    broadcast_id INTEGER,
    stored_name TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    goals INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    -- o envio ao TikTok (app/tiktok.py): '' nao enviado, sending, sent, failed
    tiktok_caption TEXT NOT NULL DEFAULT '',
    tiktok_status TEXT NOT NULL DEFAULT '',
    tiktok_error TEXT NOT NULL DEFAULT '',
    tiktok_publish_id TEXT NOT NULL DEFAULT '',
    tiktok_at TEXT NOT NULL DEFAULT '',
    -- o Instagram (app/instagram.py): o link secreto do vídeo, de onde o Instagram o busca
    public_token TEXT NOT NULL DEFAULT '',
    instagram_status TEXT NOT NULL DEFAULT '',
    instagram_error TEXT NOT NULL DEFAULT '',
    instagram_media_id TEXT NOT NULL DEFAULT '',
    instagram_url TEXT NOT NULL DEFAULT '',
    instagram_at TEXT NOT NULL DEFAULT '',
    -- o Threads (app/threads.py), com o mesmo link secreto do vídeo
    threads_status TEXT NOT NULL DEFAULT '',
    threads_error TEXT NOT NULL DEFAULT '',
    threads_media_id TEXT NOT NULL DEFAULT '',
    threads_url TEXT NOT NULL DEFAULT '',
    threads_at TEXT NOT NULL DEFAULT '',
    -- a Página do Facebook (app/facebook.py), com o mesmo link secreto do vídeo
    facebook_status TEXT NOT NULL DEFAULT '',
    facebook_error TEXT NOT NULL DEFAULT '',
    facebook_media_id TEXT NOT NULL DEFAULT '',
    facebook_url TEXT NOT NULL DEFAULT '',
    facebook_at TEXT NOT NULL DEFAULT ''
);

-- O TikTok vinculado de cada jogador (Minha conta > Vincular TikTok, app/tiktok.py): os tokens
-- do Login Kit, com video.upload - os melhores momentos das partidas dele vão como rascunho.
CREATE TABLE IF NOT EXISTS player_tiktok (
    player_id INTEGER PRIMARY KEY REFERENCES players(id) ON DELETE CASCADE,
    open_id TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    access_token TEXT NOT NULL DEFAULT '',
    refresh_token TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL DEFAULT '',
    refresh_expires_at TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    linked_at TEXT NOT NULL
);

-- Cada envio dos melhores momentos ao TikTok de um jogador (rascunho na caixa de entrada).
CREATE TABLE IF NOT EXISTS tiktok_drafts (
    highlight_id INTEGER NOT NULL REFERENCES broadcast_highlights(id) ON DELETE CASCADE,
    player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    publish_id TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (highlight_id, player_id)
);
"""


def allow_broadcast_reasons(database):
    """Bancos de antes do amistoso com "Transmissão com o YouTube" têm o CHECK de
    broadcasts.reason sem 'amistoso': a tabela é refeita (mesmos ids e colunas) com a
    definição do BROADCAST_DDL, como em allow_tournament_formats. Nenhuma tabela aponta
    para broadcasts."""
    row = database.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'broadcasts'").fetchone()
    if row is None or "'amistoso'" in row["sql"]:
        return
    ddl = _table_ddl(BROADCAST_DDL, "broadcasts", "broadcasts_new")
    database.commit()
    database.execute("PRAGMA foreign_keys = OFF")
    try:
        database.executescript("DROP TABLE IF EXISTS broadcasts_new;\n" + ddl)
        new_columns = {c["name"] for c in database.execute("PRAGMA table_info(broadcasts_new)")}
        columns = ", ".join(c["name"] for c in database.execute("PRAGMA table_info(broadcasts)")
                            if c["name"] in new_columns)
        database.executescript(f"""
            BEGIN;
            INSERT INTO broadcasts_new ({columns}) SELECT {columns} FROM broadcasts;
            DROP TABLE broadcasts;
            ALTER TABLE broadcasts_new RENAME TO broadcasts;
            COMMIT;
        """)
    except Exception:
        database.rollback()  # a tabela antiga fica como estava
        raise
    finally:
        database.execute("PRAGMA foreign_keys = ON")
    broken = database.execute("PRAGMA foreign_key_check(broadcasts)").fetchall()
    if broken:
        raise RuntimeError(f"broadcasts: {len(broken)} referência(s) quebrada(s) depois de refazer a tabela")


SITE_SETTINGS_DDL = """
CREATE TABLE IF NOT EXISTS site_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def get_setting(key, default=None):
    """Ajuste do site feito pela administração (site_settings), ou default."""
    try:
        row = get_db().execute("SELECT value FROM site_settings WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default  # banco ainda sem a tabela
    return row["value"] if row else default


def set_setting(key, value):
    db = get_db()
    db.execute("INSERT OR REPLACE INTO site_settings (key, value, updated_at) VALUES (?, ?, ?)", (key, value, now()))
    db.commit()


def init_db():
    db = get_db()
    with current_app.open_resource("schema.sql") as schema:
        db.executescript(schema.read().decode("utf-8"))
    db.executescript(PLAYERS_DDL)
    db.executescript(SITE_SETTINGS_DDL)
    ensure_player_columns(db)
    from .social import ensure_columns as ensure_social_columns
    ensure_social_columns(db)
    db.executescript(TOURNAMENTS_DDL)
    ensure_tournament_columns(db)
    db.executescript(LIVE_DDL)
    ensure_live_columns(db)
    db.executescript(BROADCAST_DDL)
    from .team_editor.store import DDL as EDITOR_DDL
    db.executescript(EDITOR_DDL)
    from .tournament.teams import seed_teams
    from .tournament.games import seed_games
    seed_teams(db)
    seed_games(db)
    db.commit()


def init_app(app):
    app.teardown_appcontext(close_db)

    @app.cli.command("init-db")
    def init_db_command():
        init_db()
        click.echo("Banco de dados inicializado.")

    @app.cli.command("create-admin")
    @click.argument("username")
    @click.password_option()
    def create_admin(username, password):
        db = get_db()
        try:
            db.execute(
                "INSERT INTO users (username, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (username, generate_password_hash(password), now(), now()),
            )
            db.commit()
        except sqlite3.IntegrityError:
            raise click.ClickException("Este usuário já existe.")
        click.echo("Administrador criado.")

    @app.cli.command("register-game")
    @click.argument("path")
    @click.argument("name", required=False)
    def register_game(path, name):
        """Cadastra um jogo do Memory Card online a partir do arquivo (.bin/.cue/.iso)."""
        from pathlib import Path
        from .memcards import content_id_for_path, get_or_create_game
        content_id = content_id_for_path(path)
        game = get_or_create_game(get_db(), content_id, name or Path(path).name)
        get_db().commit()
        click.echo(f"{game['name']}: {game['content_id']}")

    @app.cli.command("import-editor-catalog")
    def import_editor_catalog():
        """Temporada: lê os jogadores das ISOs de ARENA17_EDITOR_ISOS_DIR."""
        from .team_editor.catalog import import_all
        import_all(get_db(), app.config["EDITOR_ISOS_DIR"], app.config["EDITOR_DIR"], click.echo)

    @app.cli.command("migrate-db")
    def migrate_db_command():
        migrate_db()
        click.echo("Banco de dados atualizado.")


def migrate_db():
    """Aplica a pequena migração necessária para bancos de testes iniciais.

    Chamada tanto pelo comando `flask --app wsgi migrate-db` (uso local) quanto
    diretamente via script Python em produção, onde a CLI do Flask não
    funciona sob Python 3.9 com as dependências vendorizadas (falta
    `importlib_metadata`) - mesmo motivo pelo qual o bootstrap chama `init_db()`
    direto em vez de `flask --app wsgi init-db`.
    """
    database = get_db()
    columns = {column["name"] for column in database.execute("PRAGMA table_info(championships)")}
    if "league_name" not in columns:
        database.execute("ALTER TABLE championships ADD COLUMN league_name TEXT")
    database.execute("DROP INDEX IF EXISTS one_current_championship")
    database.execute("""
        CREATE TABLE IF NOT EXISTS live_sessions (
            id INTEGER PRIMARY KEY,
            session_id TEXT NOT NULL UNIQUE,
            app_name TEXT NOT NULL DEFAULT '',
            game_name TEXT NOT NULL DEFAULT '',
            owner_name TEXT NOT NULL DEFAULT '',
            player_names TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'live' CHECK (status IN ('live', 'finished')),
            stored_name TEXT NOT NULL,
            bytes_received INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            ended_at TEXT
        )
    """)
    live_session_columns = {column["name"] for column in database.execute("PRAGMA table_info(live_sessions)")}
    if "owner_name" not in live_session_columns:
        database.execute("ALTER TABLE live_sessions ADD COLUMN owner_name TEXT NOT NULL DEFAULT ''")
    if "duration_seconds" not in live_session_columns:
        database.execute("ALTER TABLE live_sessions ADD COLUMN duration_seconds INTEGER")
    if "state_requested_at" not in live_session_columns:
        database.execute("ALTER TABLE live_sessions ADD COLUMN state_requested_at TEXT")
    if "last_sequence" not in live_session_columns:
        database.execute("ALTER TABLE live_sessions ADD COLUMN last_sequence INTEGER NOT NULL DEFAULT -1")
    if "lost_batches" not in live_session_columns:
        database.execute("ALTER TABLE live_sessions ADD COLUMN lost_batches INTEGER NOT NULL DEFAULT 0")
    if "resume_of" not in live_session_columns:
        database.execute("ALTER TABLE live_sessions ADD COLUMN resume_of TEXT")
    file_columns = {column["name"] for column in database.execute("PRAGMA table_info(files)")}
    for column in ("md5", "archive_url", "archive_status", "archive_error", "archive_updated_at", "local_removed_at",
                   "content_id"):
        if column not in file_columns:
            database.execute(f"ALTER TABLE files ADD COLUMN {column} TEXT")
    # Antes do PLAYERS_DDL, que cria o memcards_iso_slot_idx na tabela refeita.
    allow_iso_memcards(database)
    add_iso_card_slots(database)
    database.executescript(PLAYERS_DDL)
    database.executescript(SITE_SETTINGS_DDL)
    ensure_player_columns(database)
    from .social import ensure_columns as ensure_social_columns  # os @ das redes (Minha conta)
    ensure_social_columns(database)
    ensure_tournament_columns(database)  # antes de refazer a tabela, para copiar as colunas novas
    allow_tournament_formats(database)
    allow_season_wallet(database)
    database.executescript(TOURNAMENTS_DDL)
    ensure_tournament_columns(database)
    merge_cup_formats(database)
    database.executescript(LIVE_DDL)
    ensure_live_columns(database)
    database.executescript(BROADCAST_DDL)
    if "replay" not in {column["name"] for column in database.execute("PRAGMA table_info(broadcasts)")}:
        database.execute("ALTER TABLE broadcasts ADD COLUMN replay INTEGER NOT NULL DEFAULT 0")
    allow_broadcast_reasons(database)
    agent_columns = {column["name"] for column in database.execute("PRAGMA table_info(broadcast_agents)")}
    for name, ddl in (("power_auto", "INTEGER NOT NULL DEFAULT 0"), ("idle_minutes", "INTEGER NOT NULL DEFAULT 60"),
                      ("wol_mac", "TEXT NOT NULL DEFAULT ''"), ("wol_host", "TEXT NOT NULL DEFAULT ''"),
                      ("wol_port", "INTEGER NOT NULL DEFAULT 9"), ("idle_since", "TEXT"), ("shutdown_at", "TEXT"),
                      ("wake_sent_at", "TEXT")):
        if name not in agent_columns:
            database.execute(f"ALTER TABLE broadcast_agents ADD COLUMN {name} {ddl}")
    # Os melhores momentos no Instagram (app/instagram.py) - a tabela já existia sem elas.
    highlight_columns = {column["name"] for column in database.execute("PRAGMA table_info(broadcast_highlights)")}
    for name in ("public_token", "instagram_status", "instagram_error", "instagram_media_id", "instagram_url", "instagram_at",
                 "threads_status", "threads_error", "threads_media_id", "threads_url", "threads_at",
                 "facebook_status", "facebook_error", "facebook_media_id", "facebook_url", "facebook_at"):
        if name not in highlight_columns:
            database.execute(f"ALTER TABLE broadcast_highlights ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    database.executescript(BROADCAST_DDL)  # o índice da tabela refeita
    from .team_editor.store import DDL as EDITOR_DDL
    database.executescript(EDITOR_DDL)
    # Jogos dos amistosos com placar lido do jogo de antes da tabela friendly_games.
    from .live import backfill_friendly_games
    backfill_friendly_games(database)
    from .tournament.teams import seed_teams
    from .tournament.games import seed_games
    seed_teams(database)
    seed_games(database)
    # WE3/WE4/WE2000/WE2001: os slots das ISOs com o nome de uma seleção da base viram
    # ela (nome e bandeira) - também nas partidas que já passaram (live.learn_base_teams).
    from .live import learn_base_teams
    learn_base_teams(database)
    database.execute("CREATE INDEX IF NOT EXISTS live_sessions_game_name_idx ON live_sessions(game_name)")
    database.execute("CREATE INDEX IF NOT EXISTS live_sessions_replay_idx ON live_sessions(status, duration_seconds)")
    rows = database.execute(
        "SELECT session_id, started_at, ended_at FROM live_sessions WHERE status = 'finished' AND duration_seconds IS NULL AND ended_at IS NOT NULL"
    ).fetchall()
    for row in rows:
        try:
            started = datetime.fromisoformat(row["started_at"])
            ended = datetime.fromisoformat(row["ended_at"])
        except ValueError:
            continue
        duration = max(0, int((ended - started).total_seconds()))
        database.execute(
            "UPDATE live_sessions SET duration_seconds = ? WHERE session_id = ?",
            (duration, row["session_id"]),
        )
    database.commit()
