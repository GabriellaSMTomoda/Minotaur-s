//
//  TrustedDomain.swift
//  Minotaur-s
//
//  Created by Claude Code on 26/07/26.
//

import Foundation

/// Allowlist de domínios de veículos de imprensa considerados confiáveis para a
/// feature "Verificar Notícia". Conteúdo migrado de `VerificadorView.trustedDomains`
/// (RF-03.1), movido para fora da camada de UI (RF-03.6).
/// Nesta fase a lista é estática: não editável em runtime, não atualizada remotamente (RF-03.4).
///
/// **35 veículos, 36 entradas** (DT-28, v4). O número de strings é maior que o de veículos
/// porque a Agência Gov é servida em `agenciagov.ebc.com.br`, que não casa por sufixo nem
/// com `gov.br` nem com a entrada vizinha `agenciabrasil.ebc.com.br` — precisa de entrada
/// própria. A v4 acrescentou três agências de checagem (Boatos.org, E-farsas, Comprova) e duas
/// revistas de celebridades (Caras, Contigo), depois de a extração estática ler o texto completo
/// de amostras de cada uma (`evaluation/harness/probe_domains.py`). AFP Checamos e UOL Confere
/// recusam o User-Agent do app (403); Quem e Extra chegam parciais (paywall).
struct TrustedDomain {
    private init() {}

    enum Kind: String { case journalism, factCheck, primary, encyclopedia }
    struct Profile {
        let name: String
        let kind: Kind
        let editorialOrigin: String
        let specialties: Set<String>
    }
    static let factCheckDomains = ["aosfatos.org", "www.agencialupa.org", "g1.globo.com", "estadao.com.br",
                                   "boatos.org", "e-farsas.com", "projetocomprova.com.br"]
    static func profile(for domain: String) -> Profile {
        let clean = domain.replacingOccurrences(of: "www.", with: "")
        let names = ["g1.globo.com": "G1", "aosfatos.org": "Aos Fatos", "agencialupa.org": "Lupa",
                     "agenciabrasil.ebc.com.br": "Agência Brasil", "bbc.com": "BBC", "who.int": "OMS",
                     "camara.leg.br": "Câmara dos Deputados", "senado.leg.br": "Senado Federal",
                     "tse.jus.br": "Tribunal Superior Eleitoral", "stf.jus.br": "Supremo Tribunal Federal",
                     "pt.wikipedia.org": "Wikipédia", "boatos.org": "Boatos.org", "e-farsas.com": "E-farsas",
                     "projetocomprova.com.br": "Comprova", "caras.com.br": "Caras", "contigo.com.br": "Contigo"]
        let primary = clean.hasSuffix("gov.br") || clean.hasSuffix("leg.br") || clean.hasSuffix("jus.br") || clean == "who.int"
        let factCheck = ["aosfatos.org", "agencialupa.org", "boatos.org", "e-farsas.com",
                         "projetocomprova.com.br"].contains(clean)
        let origin = clean.hasSuffix("globo.com") ? "grupo-globo" : clean.hasSuffix("ebc.com.br") ? "ebc" : clean
        let specialties: Set<String> = clean == "who.int" ? ["saude"] : clean == "tse.jus.br" ? ["eleicoes"] : []
        let encyclopedia = clean == "pt.wikipedia.org"
        return Profile(name: names[clean] ?? clean,
                       kind: encyclopedia ? .encyclopedia : primary ? .primary : factCheck ? .factCheck : .journalism,
                       editorialOrigin: origin, specialties: specialties)
    }

    /// Domínios enviados em `include_domains` na chamada de busca (RF-02.3) e usados pelo
    /// `AllowlistFilter` para descartar o que vazar (RF-03.5).
    ///
    /// Os valores são o **host real que serve o conteúdo**. Quatro entradas foram corrigidas
    /// na Fase 3 (DT-28) porque o valor antigo nunca casaria — não é nova curadoria, é
    /// correção de bug de correspondência que impedia essas fontes de retornar artigo algum.
    /// O prefixo `www.` de duas delas é intencional (é o host real); o casamento local
    /// ignora esse prefixo, ver `AllowlistFilter.matchedDomain(forHost:)`.
    static let allowlist: Set<String> = [
        "g1.globo.com",
        "oglobo.globo.com",
        "folha.uol.com.br",
        "estadao.com.br",
        "cnnbrasil.com.br",
        "veja.abril.com.br",
        "valor.globo.com",
        "exame.com",
        "r7.com",
        "terra.com.br",
        "metropoles.com",
        "poder360.com.br",
        "gauchazh.clicrbs.com.br",   // DT-28: era "gzh.com.br"
        "correiobraziliense.com.br",
        "agenciabrasil.ebc.com.br",
        "otempo.com.br",
        "www.band.com.br",           // DT-28: era "band.uol.com.br"
        "ge.globo.com",
        "aosfatos.org",
        "www.agencialupa.org",       // DT-28: era "lupa.uol.com.br"
        "bbc.com",
        "dw.com",
        "elpais.com",
        "apnews.com",
        "gov.br",                    // validação por sufixo, inclui órgãos menores (DT-20)
        "agenciagov.ebc.com.br",     // DT-28: host real da Agência Gov, não coberto por "gov.br"
        "camara.leg.br",
        "senado.leg.br",
        "stf.jus.br",
        "tse.jus.br",
        "who.int",
        "boatos.org",                // v4: checagem de boatos
        "e-farsas.com",              // v4: checagem de boatos
        "projetocomprova.com.br",    // v4: checagem colaborativa
        "caras.com.br",              // v4: celebridades
        "contigo.com.br"             // v4: celebridades
    ]
}
